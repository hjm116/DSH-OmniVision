#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive offline verification suite for OmniVision Companion v0.15.1.
Covers:
  - Python compilation of all sidecar & companion modules
  - VisionSensor diff gating, DXGI None fallback, and 1280x720 2x2 contact sheet
  - SystemAudioListener transcript ring buffer & graceful degradation
  - SafeGameDriver hard caps, focus lock, emergency stop, & thread-safe dry_run_override
  - FastReflexEngine ROI color rules & cooldown lock
  - CompanionManager budget circuit breaker, barge-in, & OcrEngine (els, meta) tuple contract
  - Real ThreadingHTTPServer end-to-end route tests (happy path + malformed inputs -> HTTP 200 ok:false)
  - Strict JS lexer check (no unterminated single/double quotes, balanced brackets/templates)
"""
from __future__ import annotations

import json
import os
import py_compile
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import numpy as np
from PIL import Image

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SIDECAR_DIR = os.path.join(REPO_ROOT, "plugin", "sidecar")
if SIDECAR_DIR not in sys.path:
    sys.path.insert(0, SIDECAR_DIR)

import omnivisiond
from companion.audio import SystemAudioListener
from companion.capture import VisionSensor
from companion.driver import MAX_HOLD_MS, MAX_SEQUENCE_STEPS, SafeGameDriver
from companion.manager import CompanionManager
from companion.reflex import FastReflexEngine


def strict_js_lexer_check(path: str) -> list[str]:
    """Zero-dependency JS lexer validating strings, template literals, regexes, and bracket balance."""
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()
    errors: list[str] = []
    i, n = 0, len(src)
    line = 1
    stack: list[tuple[str, int]] = []

    def adv(k: int = 1) -> None:
        nonlocal i, line
        for _ in range(k):
            if i < n and src[i] == "\n":
                line += 1
            i += 1

    while i < n:
        ch = src[i]
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                adv()
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            sl = line
            adv(2)
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                adv()
            if i + 1 >= n:
                errors.append(f"L{sl}: unclosed block comment")
                break
            adv(2)
            continue
        if ch in ("'", '"'):
            q = ch
            sl = line
            adv()
            while i < n:
                if src[i] == "\\":
                    adv(2)
                    continue
                if src[i] == "\n":
                    errors.append(f"L{sl}: unterminated {q} string before newline")
                    adv()
                    break
                if src[i] == q:
                    adv()
                    break
                adv()
            continue
        if ch == "`":
            sl = line
            adv()
            stack.append(("`", sl))
            while i < n and stack and stack[-1][0] == "`":
                if src[i] == "\\":
                    adv(2)
                    continue
                if src[i] == "`":
                    stack.pop()
                    adv()
                    break
                if src[i] == "$" and i + 1 < n and src[i + 1] == "{":
                    stack.append(("${", line))
                    adv(2)
                    break
                adv()
            continue
        if ch == "/":
            j = i - 1
            while j >= 0 and src[j] in " \t\r\n":
                j -= 1
            prev = src[j] if j >= 0 else ""
            if prev in "=(,[!:&|?;{" or src[max(0, j - 5) : j + 1].endswith("return"):
                sl = line
                adv()
                in_cls = False
                while i < n:
                    if src[i] == "\\":
                        adv(2)
                        continue
                    if src[i] == "\n":
                        errors.append(f"L{sl}: unterminated regex before newline")
                        break
                    if src[i] == "[":
                        in_cls = True
                    elif src[i] == "]":
                        in_cls = False
                    elif src[i] == "/" and not in_cls:
                        adv()
                        while i < n and src[i].isalpha():
                            adv()
                        break
                    adv()
                continue
        if ch in "([{":
            stack.append((ch, line))
            adv()
            continue
        if ch in ")]}":
            if ch == "}" and stack and stack[-1][0] == "${":
                stack.pop()
                adv()
                while i < n and stack and stack[-1][0] == "`":
                    if src[i] == "\\":
                        adv(2)
                        continue
                    if src[i] == "`":
                        stack.pop()
                        adv()
                        break
                    if src[i] == "$" and i + 1 < n and src[i + 1] == "{":
                        stack.append(("${", line))
                        adv(2)
                        break
                    adv()
                continue
            expected = {")": "(", "]": "[", "}": "{"}[ch]
            if not stack or stack[-1][0] != expected:
                errors.append(f"L{line}: mismatched closing {ch!r}")
            else:
                stack.pop()
            adv()
            continue
        adv()

    if stack:
        errors.append(f"unclosed tokens at EOF: {stack[:5]}")
    return errors


class _DummyOcrEngine:
    """Mimics real omnivisiond.OcrEngine (init_ms, cache_info, and run(img) -> (els, meta))."""

    init_ms = 12.3

    def cache_info(self) -> dict:
        return {"hitRate": 0.0, "cacheHits": 0, "fullRuns": 1, "detLimit": "min:736", "entries": 0}

    def run(self, img: Image.Image) -> tuple[list[dict], dict]:
        return (
            [
                {"text": "HP 420/1000", "box": [10, 10, 120, 24], "score": 0.96, "source": "ocr"},
                {"text": "NOISE_LOW_CONF", "box": [10, 40, 80, 20], "score": 0.21, "source": "ocr"},
            ],
            {"ocrMs": 12.4, "cache": "none"},
        )


class _DummyService:
    def __init__(self, frames_dir: str, with_ocr: bool = False):
        self.frames_dir = frames_dir
        self.ocr = _DummyOcrEngine() if with_ocr else None

    def resolve(self, spec):
        return (0, 0, 640, 360)

    def save_frame(self, img: Image.Image, prefix: str = "frame") -> str:
        p = os.path.join(self.frames_dir, f"{prefix}_test.jpg")
        img.save(p, format="JPEG")
        return p


class TestOmniVisionCompanionV0151(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.frames_dir = os.path.join(self.tmp.name, "frames")
        os.makedirs(self.frames_dir, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_01_all_python_files_compile(self):
        checked = 0
        for root, _, files in os.walk(SIDECAR_DIR):
            for fn in files:
                if fn.endswith(".py"):
                    py_compile.compile(os.path.join(root, fn), doraise=True)
                    checked += 1
        self.assertGreaterEqual(checked, 7)

    def test_02_strict_js_lexer_zero_errors(self):
        for rel in ["plugin/host.js", "plugin/client.js", "tests/test_host_syntax.mjs", "tools/repair_dsh_session.mjs"]:
            errs = strict_js_lexer_check(os.path.join(REPO_ROOT, rel))
            self.assertEqual(errs, [], f"{rel} has JS syntax errors: {errs}")

    def test_03_vision_sensor_diff_dxgi_fallback_and_sheet(self):
        sensor = VisionSensor(frames_dir=self.frames_dir)
        img1 = Image.fromarray(np.full((360, 640, 3), 20, dtype=np.uint8))
        img2 = Image.fromarray(np.full((360, 640, 3), 21, dtype=np.uint8))
        img3 = Image.fromarray(np.full((360, 640, 3), 180, dtype=np.uint8))

        changed1, _ = sensor.is_scene_changed(img1, threshold=4.5)
        changed2, diff2 = sensor.is_scene_changed(img2, threshold=4.5)
        changed3, diff3 = sensor.is_scene_changed(img3, threshold=4.5)
        self.assertTrue(changed1)
        self.assertFalse(changed2)
        self.assertLess(diff2, 4.5)
        self.assertEqual(sensor.static_skips, 1)
        self.assertTrue(changed3)
        self.assertGreater(diff3, 100.0)

        # Simulate DXGI returning None on static screen -> allow_fallback_on_none=True must recover!
        class _StaticDxCam:
            def grab(self, region=None):
                return None

        sensor._camera = _StaticDxCam()
        self.assertIsNone(sensor.grab_region(region=(0, 0, 100, 100), fallback_grab=lambda r: img1, allow_fallback_on_none=False))
        recovered = sensor.grab_region(region=(-10, -10, 100, 100), fallback_grab=lambda r: img1, allow_fallback_on_none=True)
        self.assertIsNotNone(recovered)

        for i in range(4):
            sensor.push_keyframe(img1 if i % 2 == 0 else img3, label=f"00:0{i}")
        out_path = sensor.save_contact_sheet()
        self.assertTrue(os.path.isfile(out_path))
        with Image.open(out_path) as sheet:
            self.assertEqual(sheet.size, (1280, 720))

    def test_04_audio_listener_buffer_and_sensevoice_discovery(self):
        audio = SystemAudioListener(data_dir=self.tmp.name)
        r = audio.push_manual_line("这波反转也太帅了吧", speaker="system", ts=1000.0)
        self.assertTrue(r["ok"])
        self.assertIn("这波反转也太帅了吧", audio.format_recent(since_ts=999.0, limit=5))
        self.assertEqual(audio.status()["bufferedLines"], 1)
        self.assertFalse(audio.capabilities()["senseVoiceModelReady"])
        # Create mock SenseVoice files in models/sense-voice/ and verify auto-discovery
        sv_dir = os.path.join(self.tmp.name, "models", "sense-voice")
        os.makedirs(sv_dir, exist_ok=True)
        with open(os.path.join(sv_dir, "model.int8.onnx"), "wb") as f:
            f.write(b"mock")
        with open(os.path.join(sv_dir, "tokens.txt"), "w", encoding="utf-8") as f:
            f.write("a 0\n")
        self.assertTrue(audio.capabilities()["senseVoiceModelReady"])

    def test_05_safe_game_driver_bounds_focus_estop_and_no_state_mutation(self):
        drv = SafeGameDriver(dry_run=True)
        drv.lock_window(1001, "TestGame")
        drv._foreground_override = 1001

        # Verify dry_run_override does NOT mutate shared drv.dry_run
        orig_dry = drv.dry_run
        res = drv.hold_key("w", duration_ms=12000, dry_run_override=True)
        self.assertEqual(drv.dry_run, orig_dry)
        self.assertTrue(res["ok"])
        self.assertTrue(res["clamped"])
        self.assertEqual(res["durationMs"], MAX_HOLD_MS)

        seq_res = drv.run_sequence([
            {"action": "tap", "key": "space"},
            {"action": "mouse_rel", "dx": 120, "dy": -30, "steps": 4},
            {"action": "mouse_click", "button": "left"},
            {"action": "wait", "ms": 50},
        ])
        self.assertTrue(seq_res["ok"])
        self.assertEqual(seq_res["steps"], 4)

        too_long = drv.run_sequence([{"action": "tap", "key": "a"}] * (MAX_SEQUENCE_STEPS + 1))
        self.assertFalse(too_long["ok"])

        drv._foreground_override = 9999
        with self.assertRaises(RuntimeError) as ctx:
            drv.tap_key("e")
        self.assertIn("WINDOW_FOCUS_LOST", str(ctx.exception))

        drv._foreground_override = 1001
        es = drv.trigger_emergency_stop("TEST_ESTOP")
        self.assertTrue(es["ok"])
        with self.assertRaises(RuntimeError) as ctx2:
            drv.tap_key("w")
        self.assertIn("EMERGENCY_STOPPED", str(ctx2.exception))
        drv.reset_stop()
        self.assertTrue(drv.tap_key("w")["ok"])

    def test_06_fast_reflex_low_hp_potion_and_cooldown(self):
        drv = SafeGameDriver(dry_run=True)
        presets_dir = os.path.join(REPO_ROOT, "presets", "games")
        reflex = FastReflexEngine(driver=drv, presets_dir=presets_dir)
        self.assertGreaterEqual(len(reflex.list_presets()), 3)
        reflex.load_preset("generic_hp_potion")

        self.assertTrue(reflex.dry_run)
        low_hp_img = Image.fromarray(np.zeros((500, 1000, 3), dtype=np.uint8))
        fired1 = reflex.evaluate_once(low_hp_img)
        self.assertEqual(len(fired1), 1)
        self.assertTrue(fired1[0]["dryRun"])
        self.assertEqual(fired1[0]["ruleId"], "low_hp_potion")
        self.assertEqual(fired1[0]["result"]["key"], "q")
        self.assertEqual(len(reflex.evaluate_once(low_hp_img)), 0)
        st_mode = reflex.set_mode("dodge_priority", dry_run=False)
        self.assertFalse(st_mode["dryRun"])
        self.assertFalse(reflex.status()["dryRun"])

    def test_07_ocr_crop_tuple_contract_and_score_filter(self):
        svc = _DummyService(self.frames_dir, with_ocr=True)
        mgr = CompanionManager(svc, dry_run=True)
        orig_grab = omnivisiond.grab
        try:
            omnivisiond.grab = lambda region=None: Image.fromarray(np.zeros((60, 160, 3), dtype=np.uint8))
            # Point manager's service module to omnivisiond for grab lookup
            svc.__class__.__module__ = omnivisiond.__name__
            out = mgr.ocr_crop({"rect": [10, 20, 160, 60], "scale": 2.0, "minScore": 0.5})
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["text"], "HP 420/1000")
            self.assertEqual(len(out["elements"]), 1)
            self.assertEqual(out["ocrMeta"]["ocrMs"], 12.4)
        finally:
            omnivisiond.grab = orig_grab

    def test_08_real_http_server_full_routes_and_error_contracts(self):
        orig_vs, orig_lw, orig_grab, orig_svc, orig_dr = (
            omnivisiond.virtual_screen,
            omnivisiond.list_windows,
            omnivisiond.grab,
            omnivisiond.SERVICE,
            omnivisiond.DATA_ROOT,
        )
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: [
                {"hwnd": 1001, "title": "PotPlayer - Ep01", "x": 0, "y": 0, "w": 1280, "h": 720, "foreground": True},
                {"hwnd": 2002, "title": "Hollow Knight", "x": 100, "y": 100, "w": 1280, "h": 720, "foreground": False},
            ]
            omnivisiond.grab = lambda region=None: Image.fromarray(np.full((360, 640, 3), 88, dtype=np.uint8))
            omnivisiond.DATA_ROOT = self.tmp.name

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"

            os.environ["OMNIVISION_DRY_RUN"] = "1"
            omnivisiond.SERVICE = omnivisiond.Service(_Args())
            omnivisiond.SERVICE.ocr = _DummyOcrEngine()
            omnivisiond.SERVICE.companion.driver._foreground_override = 1001

            srv = ThreadingHTTPServer(("127.0.0.1", 0), omnivisiond.Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            tok = omnivisiond.SERVICE.auth_token
            self.assertTrue(len(tok) >= 32)

            def req(method: str, path: str, body=None, auth_token: str | None = tok):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"} if data is not None else {}
                if auth_token is not None:
                    headers["Authorization"] = f"Bearer {auth_token}"
                r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            try:
                # Unauthenticated and wrong-token requests MUST fail with HTTP 401!
                st_unauth, out_unauth = req("GET", "/health", auth_token=None)
                self.assertEqual(st_unauth, 401)
                self.assertFalse(out_unauth["ok"])
                st_wrong, _ = req("POST", "/companion/game/act", {"action": "tap", "key": "w"}, auth_token="bad_token")
                self.assertEqual(st_wrong, 401)

                st, h = req("GET", "/health")
                self.assertEqual(st, 200)
                self.assertTrue(h["authEnabled"])
                self.assertIn("frames", h)
                self.assertIn("companion", h)

                st, m = req("POST", "/companion/mode", {"mode": "watch", "windowMatch": "PotPlayer", "enableAudio": False, "startLoop": False})
                self.assertEqual(st, 200)
                self.assertTrue(m["ok"])
                self.assertEqual(m["lockedHwnd"], 1001)

                st, cs = req("POST", "/companion/contact_sheet", {})
                self.assertEqual(st, 200)
                self.assertTrue(cs["ok"], cs)
                self.assertTrue(os.path.isfile(cs["frame"]))

                st, oc = req("POST", "/ocr_crop", {"rect": [0, 0, 120, 40], "scale": 2.0})
                self.assertEqual(st, 200)
                self.assertTrue(oc["ok"])
                self.assertEqual(oc["text"], "HP 420/1000")

                # Reflex start MUST default to dryRun=True when dryRun is omitted!
                st_r, rf_start = req("POST", "/companion/reflex/start", {"preset": "generic_hp_potion"})
                self.assertEqual(st_r, 200)
                self.assertTrue(rf_start["ok"])
                self.assertTrue(rf_start["dryRun"])
                self.assertTrue(req("POST", "/companion/reflex/stop", {})[1]["ok"])

                # Malformed inputs & safety blocks MUST return HTTP 200 {ok: False}, NEVER HTTP 500!
                bad_reqs = [
                    ("POST", "/companion/game/act", {"action": "tap"}),
                    ("POST", "/companion/game/act", {"action": "hold"}),
                    ("POST", "/companion/game/act", {"action": "tap", "key": "UNKNOWN_XYZ"}),
                    ("POST", "/companion/game/act", {"action": "sequence", "steps": [{"action": "tap"}]}),
                    ("POST", "/companion/game/act", {"action": "mouse_rel", "steps": "bad"}),
                    ("POST", "/companion/mode", {"mode": "watch", "maxFramesPerHour": "abc"}),
                    ("POST", "/companion/reflex/start", {"preset": "../../etc/passwd"}),
                    ("POST", "/companion/reflex/unknown_op", {}),
                ]
                for bm, bp, bb in bad_reqs:
                    bst, bout = req(bm, bp, bb)
                    self.assertEqual(bst, 200, f"Expected HTTP 200 graceful error for {bp} {bb}, got {bst}: {bout}")
                    self.assertFalse(bout["ok"], f"Expected ok=False for {bp} {bb}, got {bout}")

                # Emergency stop block -> HTTP 200 ok:False -> reset_stop -> HTTP 200 ok:True
                self.assertTrue(req("POST", "/companion/game/act", {"action": "emergency_stop"})[1]["ok"])
                # F12 / emergency_stop MUST switch mode back to passive!
                st_after_es, cs_es = req("GET", "/companion/status")
                self.assertEqual(st_after_es, 200)
                self.assertEqual(cs_es["mode"], "passive")
                # vision_action (/act) MUST ALSO be blocked by emergency stop!
                st_act_blk, out_act_blk = req("POST", "/act", {"action": "key", "key": "enter"})
                self.assertEqual(st_act_blk, 200)
                self.assertFalse(out_act_blk["ok"])
                self.assertIn("EMERGENCY_STOPPED", out_act_blk["error"])
                st_blk, out_blk = req("POST", "/companion/game/act", {"action": "tap", "key": "w", "dryRun": True})
                self.assertEqual(st_blk, 200)
                self.assertFalse(out_blk["ok"])
                self.assertIn("EMERGENCY_STOPPED", out_blk["error"])
                # V3e: reset_stop without userInitiated=True MUST be rejected!
                st_rs_no, out_rs_no = req("POST", "/companion/game/act", {"action": "reset_stop"})
                self.assertEqual(st_rs_no, 200)
                self.assertFalse(out_rs_no["ok"])
                self.assertIn("RESET_STOP_USER_ONLY", out_rs_no["error"])
                self.assertTrue(req("POST", "/companion/game/act", {"action": "reset_stop", "userInitiated": True})[1]["ok"])
                self.assertTrue(req("POST", "/companion/game/act", {"action": "tap", "key": "w", "dryRun": True})[1]["ok"])
            finally:
                srv.shutdown()
                srv.server_close()
                omnivisiond.SERVICE.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.grab = orig_grab
            omnivisiond.SERVICE = orig_svc
            omnivisiond.DATA_ROOT = orig_dr

    def test_09_manifest_and_host_features_integrity(self):
        with open(os.path.join(REPO_ROOT, "plugin", "package.json"), "r", encoding="utf-8") as f:
            pkg = json.load(f)
        self.assertEqual(pkg["version"], "0.17.12")

        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        self.assertIn("writeFileSync", host_txt.splitlines()[15])
        self.assertIn("statSync", host_txt.splitlines()[15])
        self.assertIn("companion.polling", host_txt)
        self.assertIn("if (sub === 'reset' || sub === 'unlock')", host_txt)
        self.assertIn("d.companion", host_txt)
        for tool_name in [
            "companion_mode",
            "companion_watch_frame",
            "companion_game_act",
            "companion_reflex",
            "vision_ocr_crop",
        ]:
            self.assertIn(f"name: '{tool_name}'", host_txt)
        self.assertIn("runtime.profile === 'energy'", host_txt)
        self.assertIn("reflexDryRun", host_txt)

        with open(os.path.join(REPO_ROOT, "plugin", "client.js"), "r", encoding="utf-8") as f:
            client_txt = f.read()
        self.assertIn("parseLiveStateFromText", client_txt)
        self.assertIn("useState('standard')", client_txt)

        with open(os.path.join(REPO_ROOT, "install.ps1"), "r", encoding="utf-8-sig") as f:
            ps1_txt = f.read()
        self.assertIn("$dedupBundles", ps1_txt)
        self.assertIn("[string]$VenvDir", ps1_txt)
        self.assertIn("python  = $venvPy", ps1_txt)
        self.assertIn("hf-mirror.com", ps1_txt)
        self.assertIn("Resolve-FullPath", ps1_txt)
        self.assertIn("[pscustomobject]@{", ps1_txt)
        self.assertIn("[string]$PluginDir", ps1_txt)
        self.assertIn("写入自检失败：$cfgPath", ps1_txt)
        self.assertIn("transientRetries", host_txt)
        self.assertIn("consecutiveErrors", host_txt)
        self.assertIn("retryOnNetErr", host_txt)

        readme_path = os.path.join(REPO_ROOT, "README.md")
        self.assertTrue(os.path.isfile(readme_path))
        with open(readme_path, "r", encoding="utf-8") as f:
            readme_txt = f.read()
        self.assertIn("反作弊", readme_txt)
        self.assertIn("DirectInput", readme_txt)
        self.assertIn("WASAPI", readme_txt)
        self.assertIn("隐私", readme_txt)
        self.assertIn("SenseVoiceSmall", readme_txt)



    def test_10_v016_tts_ptt_danmaku_and_http_routes(self):
        from companion.tts import TTSEngine, is_silent_text, split_sentences

        self.assertTrue(is_silent_text("[SILENT]"))
        self.assertTrue(is_silent_text("  [silent] "))
        self.assertFalse(is_silent_text("这波操作太秀了"))
        sents = split_sentences("第一句不错！第二句**太强了**？https://example.com 结束。")
        self.assertEqual(len(sents), 3)

        orig_vs, orig_lw, orig_grab, orig_svc, orig_dr = (
            omnivisiond.virtual_screen,
            omnivisiond.list_windows,
            omnivisiond.grab,
            omnivisiond.SERVICE,
            omnivisiond.DATA_ROOT,
        )
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: [
                {"hwnd": 1001, "title": "PotPlayer - Ep02", "x": 0, "y": 0, "w": 1280, "h": 720, "foreground": True},
            ]
            omnivisiond.grab = lambda region=None: Image.fromarray(np.full((360, 640, 3), 66, dtype=np.uint8))
            omnivisiond.DATA_ROOT = self.tmp.name

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"

            os.environ["OMNIVISION_DRY_RUN"] = "1"
            omnivisiond.SERVICE = omnivisiond.Service(_Args())
            srv = ThreadingHTTPServer(("127.0.0.1", 0), omnivisiond.Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            tok = omnivisiond.SERVICE.auth_token
            def req(method: str, path: str, body=None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Authorization": f"Bearer {tok}"}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            try:
                # 1) TTS presets & config & [SILENT] skip & dryRun speak
                st, plist = req("GET", "/companion/tts/presets")
                self.assertEqual(st, 200)
                ids = [p["id"] for p in plist["presets"]]
                for expected in ("edge_tts", "gpt_sovits", "fish_speech", "cosyvoice", "windows_sapi"):
                    self.assertIn(expected, ids)

                st, cfg = req("POST", "/companion/tts/config", {"preset": "fish_speech", "enabled": True, "dryRun": True})
                self.assertEqual(st, 200)
                self.assertTrue(cfg["ok"])
                self.assertTrue(cfg["enabled"])
                self.assertEqual(cfg["preset"], "fish_speech")

                st, sk = req("POST", "/companion/tts/speak", {"text": "[SILENT]"})
                self.assertEqual(st, 200)
                self.assertTrue(sk["skipped"])

                st, sp = req("POST", "/companion/tts/speak", {"text": "哇这波反转绝了！主角太帅了！", "danmaku": True})
                self.assertEqual(st, 200)
                self.assertTrue(sp["ok"])
                self.assertEqual(sp["queued"], 2)
                self.assertTrue(sp["danmaku"]["ok"])

                # Danmaku poll must contain the non-silent item, NOT [SILENT]
                st, dm = req("GET", "/companion/danmaku/events?after=0&limit=10")
                self.assertEqual(st, 200)
                self.assertEqual(len(dm["items"]), 1)
                self.assertIn("反转绝了", dm["items"][0]["text"])

                # Interrupt TTS
                st, intr = req("POST", "/companion/tts/interrupt", {"reason": "TEST"})
                self.assertEqual(st, 200)
                self.assertTrue(intr["interrupted"])

                # 2) PTT enable + invalid hotkey graceful error + simulate -> barge-in + ptt_voice event
                st, bad_ptt = req("POST", "/companion/ptt/enable", {"hotkey": "invalid_xyz"})
                self.assertEqual(st, 200)
                self.assertFalse(bad_ptt["ok"])

                st, ok_ptt = req("POST", "/companion/ptt/enable", {"hotkey": "f9"})
                self.assertEqual(st, 200)
                self.assertTrue(ok_ptt["ok"])
                self.assertEqual(ok_ptt["hotkey"], "f9")

                st, sim = req("POST", "/companion/ptt/simulate", {"text": "别剧透，换个打法", "durationS": 1.2})
                self.assertEqual(st, 200)
                self.assertTrue(sim["ok"])

                # Verify barge_in was triggered and ptt_voice event is queued
                st, cst = req("GET", "/companion/status")
                self.assertTrue(cst["bargeInPaused"])
                st, evs = req("GET", "/companion/events?after=0&limit=5")
                self.assertEqual(len(evs["events"]), 1)
                self.assertEqual(evs["events"][0]["kind"], "ptt_voice")
                self.assertEqual(evs["events"][0]["transcript"], "别剧透，换个打法")
            finally:
                srv.shutdown()
                srv.server_close()
                omnivisiond.SERVICE.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.grab = orig_grab
            omnivisiond.SERVICE = orig_svc
            omnivisiond.DATA_ROOT = orig_dr

    def test_11_v016_repo_hygiene_and_host_tools(self):
        for rel in [".gitignore", ".github/workflows/ci.yml", "LICENSE", "THIRD-PARTY-NOTICES.md", "CONTRIBUTING.md", "CHANGELOG.md"]:
            self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, rel)), f"Missing {rel}")
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        for tname in ("companion_speak", "companion_tts", "companion_ptt"):
            self.assertIn(f"name: '{tname}'", host_txt)
        self.assertIn("attachImage", host_txt)
        with open(os.path.join(REPO_ROOT, "plugin", "client.js"), "r", encoding="utf-8") as f:
            client_txt = f.read()
        self.assertIn("latestAssistantFromStore", client_txt)
        self.assertIn("latestAssistantFromDom", client_txt)
        self.assertIn("DanmakuLayer", client_txt)



    def test_12_v0161_tts_autoenable_cors_and_watch_frame_fallback(self):
        # 1) Explicit speak when TTS is disabled MUST auto-enable TTS (autoEnable=True default)
        orig_vs, orig_lw, orig_grab, orig_svc, orig_dr = (
            omnivisiond.virtual_screen,
            omnivisiond.list_windows,
            omnivisiond.grab,
            omnivisiond.SERVICE,
            omnivisiond.DATA_ROOT,
        )
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: [
                {"hwnd": 1001, "title": "哔哩哔哩 - Edge", "x": 0, "y": 0, "w": 1280, "h": 720, "foreground": True},
            ]
            omnivisiond.grab = lambda region=None: Image.fromarray(np.full((360, 640, 3), 77, dtype=np.uint8))
            omnivisiond.DATA_ROOT = self.tmp.name

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"

            os.environ["OMNIVISION_DRY_RUN"] = "1"
            omnivisiond.SERVICE = omnivisiond.Service(_Args())
            srv = ThreadingHTTPServer(("127.0.0.1", 0), omnivisiond.Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            try:
                tok = omnivisiond.SERVICE.auth_token
                auth_h = {"Authorization": f"Bearer {tok}"}
                # Verify wildcard CORS is REMOVED and Bearer auth is enforced on /companion/danmaku/events
                req_dm = urllib.request.Request(base + "/companion/danmaku/events?after=0&limit=5", headers=auth_h)
                with urllib.request.urlopen(req_dm, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIsNone(resp.headers.get("access-control-allow-origin"))

                # Verify TTS starts disabled, autoEnable=False skips, and default explicit speak auto-enables!
                st0 = json.loads(urllib.request.urlopen(urllib.request.Request(base + "/companion/tts/status", headers=auth_h), timeout=10).read().decode("utf-8"))
                self.assertFalse(st0["enabled"])

                req_skip = urllib.request.Request(
                    base + "/companion/tts/speak",
                    data=json.dumps({"text": "后台自动测试", "autoEnable": False, "dryRun": True}).encode("utf-8"),
                    headers={**auth_h, "Content-Type": "application/json"},
                    method="POST",
                )
                out_skip = json.loads(urllib.request.urlopen(req_skip, timeout=10).read().decode("utf-8"))
                self.assertTrue(out_skip["skipped"])
                self.assertEqual(out_skip["reason"], "TTS_DISABLED")

                req_auto = urllib.request.Request(
                    base + "/companion/tts/speak",
                    data=json.dumps({"text": "你好，测试自动开启语音", "dryRun": True}).encode("utf-8"),
                    headers={**auth_h, "Content-Type": "application/json"},
                    method="POST",
                )
                out_auto = json.loads(urllib.request.urlopen(req_auto, timeout=10).read().decode("utf-8"))
                self.assertTrue(out_auto["ok"])
                self.assertTrue(out_auto["enabled"])
                self.assertTrue(out_auto["autoEnabled"])
                self.assertEqual(out_auto["queued"], 1)

                # Verify host.js has attachImage dual-format fallback & companion_tts speak support
                with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
                    host_txt = f.read()
                self.assertIn("attachImageOk", host_txt)
                self.assertIn("extractLastAssistantFromSession", host_txt)
                self.assertIn("if (op === 'speak')", host_txt)
                self.assertIn("Bearer ${this.token}", host_txt)
            finally:
                srv.shutdown()
                srv.server_close()
                omnivisiond.SERVICE.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.grab = orig_grab
            omnivisiond.SERVICE = orig_svc
            omnivisiond.DATA_ROOT = orig_dr



    def test_13_v0162_event_coalescing_indefinite_pause_and_sanitize_hooks(self):
        svc = _DummyService(self.frames_dir)
        mgr = CompanionManager(svc, dry_run=True)
        mgr.set_mode({"mode": "watch", "windowMatch": "Bilibili", "enableAudio": False, "startLoop": False})

        # Push 4 unpolled watch_frame events -> MUST coalesce into 1 latest frame with concatenated transcripts!
        mgr._push_event({"kind": "watch_frame", "mode": "watch", "frame": "f1.jpg", "transcript": "台词1"})
        mgr._push_event({"kind": "watch_frame", "mode": "watch", "frame": "f2.jpg", "transcript": "台词2"})
        mgr._push_event({"kind": "watch_frame", "mode": "watch", "frame": "f3.jpg", "transcript": "台词3"})
        # Push a ptt_voice event -> MUST NOT be merged into watch_frame!
        mgr._push_event({"kind": "ptt_voice", "mode": "watch", "transcript": "停一下"})

        polled = mgr.poll_events(after=0, limit=10)
        self.assertEqual(len(polled["events"]), 2)
        self.assertEqual(polled["events"][0]["kind"], "watch_frame")
        self.assertEqual(polled["events"][0]["frame"], "f3.jpg")
        self.assertEqual(polled["events"][0]["coalescedCount"], 3)
        self.assertIn("台词1", polled["events"][0]["transcript"])
        self.assertIn("台词3", polled["events"][0]["transcript"])
        self.assertEqual(polled["events"][1]["kind"], "ptt_voice")
        self.assertEqual(mgr.coalesced_merges, 2)

        # Indefinite manual pause (duration_s=0)
        p_res = mgr.barge_in("pause", duration_s=0)
        self.assertTrue(p_res["paused"])
        self.assertTrue(p_res["indefinite"])
        self.assertEqual(p_res["until"], 0.0)
        self.assertTrue(mgr.status()["bargeInIndefinite"])
        r_res = mgr.barge_in("resume")
        self.assertFalse(r_res["paused"])

        # Verify host.js & client.js contain v0.16.2 anti-brick, replyWatcher, MutationObserver & pause/resume
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        for sym in [
            "resolveModelSupportsImage",
            "rewriteMessagesForModel",
            "createPreStepHandler",
            "ctx.on('agent/pre-step'",
            "registerDshImageAttachment",
            "coalesceCompanionEvents",
            "startReplyWatcher",
            "if (sub === 'pause')",
            "pre-step增量防毒",
            "tools/repair_dsh_session.mjs",
        ]:
            self.assertIn(sym, host_txt)
        self.assertNotIn("name: 'companion_sanitize'", host_txt)
        self.assertNotIn("自动救活存量毒会话", host_txt)
        with open(os.path.join(REPO_ROOT, "README.md"), "r", encoding="utf-8") as f:
            readme_txt_v6 = f.read()
        self.assertNotIn("自动救活存量毒会话", readme_txt_v6)
        self.assertIn("tools/repair_dsh_session.mjs", readme_txt_v6)
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, "tools", "repair_dsh_session.mjs")))
        with open(os.path.join(REPO_ROOT, "tools", "repair_dsh_session.mjs"), "r", encoding="utf-8") as f:
            rep_js_txt = f.read()
        for sym in ["findRepeatingTurns", "rollbackRecordsToSeq", "--find-repeats", "--rollback-seq", "scanZstdFrames", "skippableCount", "process.platform === 'win32'"]:
            self.assertIn(sym, rep_js_txt)
        self.assertIn("--find-repeats", readme_txt_v6)
        self.assertIn("--rollback-seq", readme_txt_v6)

        with open(os.path.join(REPO_ROOT, "plugin", "client.js"), "r", encoding="utf-8") as f:
            client_txt = f.read()
        inject_slice = host_txt[host_txt.find("async function injectCompanionEvent("):host_txt.find("async function pollCompanion()")]
        self.assertNotIn("type: 'image_url'", inject_slice)
        self.assertIn("attachment: { attachmentId }", inject_slice)
        with open(os.path.join(REPO_ROOT, "tests", "test_host_syntax.mjs"), "r", encoding="utf-8") as f:
            mjs_txt = f.read()
        self.assertIn("import { fileURLToPath, pathToFileURL } from 'node:url'", mjs_txt)
        self.assertIn("pathToFileURL(", mjs_txt)
        for sym in ["MutationObserver", "unwrapMessageObj", "暂停推送", "恢复推送"]:
            self.assertIn(sym, client_txt)
        mgr.close()



    def test_14_v0169_all_nine_legacy_fixes_and_guards(self):
        # 1) look_frame with use_icons=True MUST NOT raise NameError
        orig_vs, orig_lw, orig_dr = omnivisiond.virtual_screen, omnivisiond.list_windows, omnivisiond.DATA_ROOT
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: [
                {"hwnd": 2002, "title": "Hollow Knight", "x": 0, "y": 0, "w": 1280, "h": 720, "foreground": True},
            ]
            omnivisiond.DATA_ROOT = self.tmp.name

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "energy"
                auth_token = "test_secret_token_0123456789abcdef0123456789"

            svc = omnivisiond.Service(_Args())
            try:
                sample_img = os.path.join(self.frames_dir, "sample.jpg")
                Image.fromarray(np.full((120, 200, 3), 50, dtype=np.uint8)).save(sample_img, "JPEG")
                lf = svc.look_frame(sample_img, max_n=10, min_score=0.5, use_ocr=False, use_icons=True, icon_engine="opencv")
                self.assertTrue(lf["ok"])

                # 2) backend="local" failure MUST degrade to "off", NEVER call cloud call_llm!
                orig_ensure = omnivisiond.ensure_llama
                orig_cloud = omnivisiond.call_llm
                cloud_called = []
                try:
                    def _fail_local():
                        raise RuntimeError("local llama down")
                    def _spy_cloud(*a, **kw):
                        cloud_called.append(True)
                        raise RuntimeError("cloud should never be called")
                    omnivisiond.ensure_llama = _fail_local
                    omnivisiond.call_llm = _spy_cloud
                    u = svc.understand({"frame": sample_img, "backend": "local"})
                    self.assertEqual(u["backend"], "off")
                    self.assertEqual(len(cloud_called), 0, "local backend failure MUST NOT auto-escalate to cloud!")
                finally:
                    omnivisiond.ensure_llama = orig_ensure
                    omnivisiond.call_llm = orig_cloud

                # 3) Un-locked window MUST refuse real (eff_dry=False) game input with WINDOW_NOT_LOCKED!
                drv = svc.companion.driver
                drv.lock_window(None, "")
                with self.assertRaises(RuntimeError) as ctx_nl:
                    drv._assert_safe(check_focus=True, eff_dry=False)
                self.assertIn("WINDOW_NOT_LOCKED", str(ctx_nl.exception))

                # 4) F12 / emergency_stop MUST switch CompanionManager mode to passive & stop reflex!
                svc.companion.set_mode({"mode": "game_action", "windowMatch": "Hollow", "startLoop": False})
                svc.companion.reflex.start("generic_hp_potion", grab_fn=lambda: None, dry_run=True)
                self.assertEqual(svc.companion.mode, "game_action")
                self.assertTrue(svc.companion.reflex.running)
                es = drv.trigger_emergency_stop("F12_HOTKEY")
                self.assertTrue(es["switchedPassive"])
                self.assertEqual(svc.companion.mode, "passive")
                self.assertFalse(svc.companion.reflex.running)

                # 5) vision_action (svc.act) MUST be blocked while e-stop is active!
                act_res = svc.act({"action": "key", "key": "enter"})
                self.assertFalse(act_res["ok"])
                self.assertIn("EMERGENCY_STOPPED", act_res["error"])
                drv.reset_stop()

                # 6) Automatic screenshot pruning: MUST prune plugin-named frames (in subdir AND legacy dir)
                #    AND MUST preserve ALL non-plugin user images untouched!
                prune_base = os.path.join(self.tmp.name, "prune_test_user_dir")
                prune_sub = omnivisiond.resolve_managed_frames_dir(prune_base)
                os.makedirs(prune_sub, exist_ok=True)
                now = os.path.getmtime(sample_img)
                # Put 4 old non-plugin user photos in BOTH base dir and subdir
                user_imgs = [
                    os.path.join(prune_base, "family_photo.jpg"),
                    os.path.join(prune_base, "wedding_2019.JPG"),
                    os.path.join(prune_base, "design_mockup.png"),
                    os.path.join(prune_sub, "f_00.jpg"),
                ]
                for up in user_imgs:
                    with open(up, "wb") as f:
                        f.write(b"user-photo")
                    os.utime(up, (now - 400 * 86400, now - 400 * 86400))
                # Put 2 old plugin-named frames in legacy base dir + 10 plugin-named frames in managed subdir
                legacy_old_1 = os.path.join(prune_base, "20250101-120000_001.jpg")
                legacy_old_2 = os.path.join(prune_base, "sheet_1700000000000.jpg")
                for lp in (legacy_old_1, legacy_old_2):
                    with open(lp, "wb") as f:
                        f.write(b"legacy-frame")
                    os.utime(lp, (now - 72 * 3600, now - 72 * 3600))
                for idx in range(10):
                    p = os.path.join(prune_sub, f"20261127-1200{idx:02d}_{idx:03d}_look.jpg")
                    with open(p, "wb") as f:
                        f.write(b"plugin-frame")
                    mt = (now - 48 * 3600) if idx < 2 else (now - (10 - idx) * 10)
                    os.utime(p, (mt, mt))

                pr = omnivisiond.prune_frames_dir(prune_sub, max_files=5, max_age_hours=24.0, legacy_dir=prune_base)
                self.assertTrue(pr["ok"])
                self.assertEqual(pr["pruned"], 7)   # 2 legacy old + 2 subdir old + 3 excess
                self.assertEqual(pr["remaining"], 5)
                self.assertFalse(os.path.exists(legacy_old_1))
                self.assertFalse(os.path.exists(legacy_old_2))
                for up in user_imgs:
                    self.assertTrue(os.path.exists(up), f"User image MUST NOT be deleted: {up}")

                # 7) allowCloud=False MUST block explicit backend='cloud', ask(question=...), and cloudCalls MUST be 0!
                orig_cloud2 = omnivisiond.call_llm
                cloud_hits = []
                try:
                    omnivisiond.call_llm = lambda *a, **kw: cloud_hits.append(True)
                    u_cloud = svc.understand({"frame": sample_img, "backend": "cloud"})
                    self.assertEqual(u_cloud["backend"], "off")
                    u_ask = svc.understand({"frame": sample_img, "question": "这是什么", "backend": "cloud"})
                    self.assertTrue(u_ask["refused"])
                    self.assertEqual(len(cloud_hits), 0)
                    h_now = svc.health()
                    self.assertEqual(h_now["allowCloud"], False)
                    self.assertEqual(h_now["cloudCalls"], 0)
                    self.assertEqual(h_now["semantic"]["cloudCalls"], 0)
                finally:
                    omnivisiond.call_llm = orig_cloud2
            finally:
                svc.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.DATA_ROOT = orig_dr

        # 7) Static checks: AGPL-3.0 license notice, waterfall next(), cfg.runtime = runtime, --write default dry-run
        with open(os.path.join(REPO_ROOT, "THIRD-PARTY-NOTICES.md"), "r", encoding="utf-8") as f:
            tpn = f.read()
        self.assertIn("AGPL-3.0", tpn)
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        self.assertIn("const decision = await next()", host_txt)
        self.assertIn("decision?.kind !== 'enter'", host_txt)
        self.assertIn("cfg.runtime = runtime", host_txt)
        self.assertIn("modelSelection", host_txt)
        self.assertIn("resolveModelInfo", host_txt)
        self.assertIn("allowCloud", host_txt)
        self.assertIn("RESET_STOP_USER_ONLY", host_txt)
        with open(os.path.join(REPO_ROOT, "tools", "repair_dsh_session.mjs"), "r", encoding="utf-8") as f:
            rep_txt = f.read()
        self.assertIn("parseCliArgs", rep_txt)
        self.assertIn("--write", rep_txt)
        self.assertIn("未知参数", rep_txt)
        self.assertIn("[安全拦截]", rep_txt)



    def test_15_v01611_live_allowcloud_header_spoof_guard_and_install_bak(self):
        orig_vs, orig_lw, orig_grab, orig_svc, orig_dr, orig_llm = (
            omnivisiond.virtual_screen,
            omnivisiond.list_windows,
            omnivisiond.grab,
            omnivisiond.SERVICE,
            omnivisiond.DATA_ROOT,
            omnivisiond.call_llm,
        )
        cloud_calls_seen = []
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: []
            omnivisiond.grab = lambda region=None: Image.fromarray(np.full((120, 200, 3), 80, dtype=np.uint8))
            omnivisiond.DATA_ROOT = self.tmp.name

            def _fake_cloud(prompt, b64, model, timeout=90.0):
                cloud_calls_seen.append(model)
                return {}, {"content": "云端模拟回答", "model": model, "usage": {}, "latencyMs": 1}

            omnivisiond.call_llm = _fake_cloud
            os.environ["DASHSCOPE_API_KEY"] = "sk-smoke-fake"

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"
                allow_cloud = False
                auth_token = "v1611_test_token_0123456789abcdef0123456789"

            omnivisiond.SERVICE = omnivisiond.Service(_Args())
            srv = ThreadingHTTPServer(("127.0.0.1", 0), omnivisiond.Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            tok = omnivisiond.SERVICE.auth_token
            shot = os.path.join(self.frames_dir, "t15_shot.jpg")
            Image.fromarray(np.full((120, 200, 3), 80, dtype=np.uint8)).save(shot, "JPEG")

            def post_und(body, cloud_hdr=None):
                hdrs = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
                if cloud_hdr is not None:
                    hdrs["X-OmniVision-Allow-Cloud"] = cloud_hdr
                r = urllib.request.Request(base + "/understand", data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            try:
                # 1) Spoofing _hostAllowCloud=True in JSON body while header is '0' MUST be blocked!
                st, out_spoof = post_und({"frame": shot, "question": "q1", "backend": "cloud", "_hostAllowCloud": True}, cloud_hdr="0")
                self.assertEqual(st, 200)
                self.assertTrue(out_spoof["refused"])
                self.assertEqual(len(cloud_calls_seen), 0)

                # 2) Header '1' enables cloud LIVE without restarting sidecar (and preserves emergency_stop!)
                omnivisiond.SERVICE.companion.driver.trigger_emergency_stop("T1_SMOKE")
                st, out_ok = post_und({"frame": shot, "question": "q2", "backend": "cloud"}, cloud_hdr="1")
                self.assertEqual(st, 200)
                self.assertFalse(out_ok["refused"])
                self.assertEqual(len(cloud_calls_seen), 1)
                self.assertTrue(omnivisiond.SERVICE.companion.driver.emergency_stop_event.is_set())

                # 3) Header '0' immediately disables cloud again WITHOUT restart!
                st, out_off = post_und({"frame": shot, "question": "q3", "backend": "cloud"}, cloud_hdr="0")
                self.assertEqual(st, 200)
                self.assertTrue(out_off["refused"])
                self.assertEqual(len(cloud_calls_seen), 1)

                # 4) GET /health reflects live X-OmniVision-Allow-Cloud header
                req_h1 = urllib.request.Request(base + "/health", headers={"Authorization": f"Bearer {tok}", "X-OmniVision-Allow-Cloud": "1"})
                h1 = json.loads(urllib.request.urlopen(req_h1, timeout=10).read().decode("utf-8"))
                self.assertTrue(h1["allowCloud"])
                self.assertEqual(h1["cloudCalls"], 1)
            finally:
                srv.shutdown()
                srv.server_close()
                omnivisiond.SERVICE.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.grab = orig_grab
            omnivisiond.SERVICE = orig_svc
            omnivisiond.DATA_ROOT = orig_dr
            omnivisiond.call_llm = orig_llm

        # 5) Static checks for T1/T2/T3 & install.ps1 non-destructive backup
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        self.assertIn("side.onRestart = async", host_txt)
        self.assertIn("llm-unavailable-keep-image", host_txt)
        self.assertIn("inputModalities-undefined-keep-image", host_txt)
        # settings/document-updated must NOT call side.stop()
        su_idx = host_txt.find("ctx.on('settings/document-updated'")
        su_slice = host_txt[su_idx : su_idx + 450]
        self.assertNotIn("side.stop()", su_slice)
        with open(os.path.join(REPO_ROOT, "install.ps1"), "r", encoding="utf-8-sig") as f:
            ps1_txt = f.read()
        self.assertIn("if (Test-Path $baseBakPath)", ps1_txt)
        self.assertNotIn("Copy-Item $pkgPath $bakPath -Force\n        Write-Utf8NoBom", ps1_txt)



    def test_16_v01612_command_optional_inject_warn_and_readme_alignment(self):
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        for sym in [
            "const COMMAND_DEF = {",
            "name: 'omnivision'",
            "const directCommands = serviceOf('commands')",
            "ctx.inject(['commands'], (cmdCtx) => {",
            "pluginLogger?.warn?.(",
            "const d = await applyProfile(pp, { persist: true })",
        ]:
            self.assertIn(sym, host_txt, f"Missing expected v0.16.12 command symbol in host.js: {sym}")

        with open(os.path.join(REPO_ROOT, "tests", "test_host_syntax.mjs"), "r", encoding="utf-8") as f:
            mjs_txt = f.read()
        for sym in [
            "regCallsA1.length, 1",
            "regCallsA2.length, 1",
            "regCallsA2[0].name, 'omnivision'",
            "warnsB1.length >= 1",
            "warnsB3.length >= 1",
        ]:
            self.assertIn(sym, mjs_txt, f"Missing v0.16.12 command registration test in test_host_syntax.mjs: {sym}")

        # Verify README documents all key implemented commands and explicitly marks unimplemented/retired ones
        with open(os.path.join(REPO_ROOT, "README.md"), "r", encoding="utf-8") as f:
            rm_txt = f.read()
        for entry in [
            "/omnivision status",
            "/omnivision mode status",
            "/omnivision stop",
            "/omnivision reset",
            "/omnivision bargein",
            "/omnivision speak",
            "/omnivision tts",
            "/omnivision ptt",
            "/omnivision danmaku",
            "**未实现**",
            "**已退役**",
        ]:
            self.assertIn(entry, rm_txt, f"README missing command alignment entry: {entry}")



    def test_17_v01613_f12_short_tap_window_not_found_eager_boot_and_uninstall_order(self):
        # 1) F12 short tap (<50ms): GetAsyncKeyState returns 0x0001 (bit 15=0, bit 0 latch=1) -> MUST trigger e-stop!
        from companion import driver as drv_mod

        orig_u32 = drv_mod._user32
        try:
            class _MockUser32ShortTap:
                def __init__(self):
                    self.seq = [0x0000, 0x0001, 0x0000]
                    self.idx = 0
                def GetAsyncKeyState(self, vk):
                    v = self.seq[min(self.idx, len(self.seq) - 1)]
                    self.idx += 1
                    return v

            drv_mod._user32 = _MockUser32ShortTap()
            svc = _DummyService(self.frames_dir)
            mgr = CompanionManager(svc, dry_run=True)
            mgr.mode = "watch"
            self.assertFalse(mgr.driver._poll_f12_once())
            self.assertFalse(mgr.driver.emergency_stop_event.is_set())
            # Second poll sees 0x0001 latch from a <15ms tap that already released -> MUST trigger e-stop + passive!
            self.assertTrue(mgr.driver._poll_f12_once())
            self.assertTrue(mgr.driver.emergency_stop_event.is_set())
            self.assertEqual(mgr.mode, "passive")
            mgr.close()
        finally:
            drv_mod._user32 = orig_u32

        # 2) watch / game mode with nonexistent windowMatch MUST return ok=False WINDOW_NOT_FOUND!
        orig_vs, orig_lw, orig_dr = omnivisiond.virtual_screen, omnivisiond.list_windows, omnivisiond.DATA_ROOT
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: [
                {"hwnd": 1001, "title": "PotPlayer - Ep01", "x": 0, "y": 0, "w": 1280, "h": 720, "foreground": True},
            ]
            omnivisiond.DATA_ROOT = self.tmp.name

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"
                allow_cloud = False
                auth_token = "v1613_test_token_0123456789abcdef0123456789"

            real_svc = omnivisiond.Service(_Args())
            try:
                bad_res = real_svc.companion.set_mode(
                    {"mode": "watch", "windowMatch": "根本不存在的窗口标题XYZ", "enableAudio": False, "startLoop": False}
                )
                self.assertFalse(bad_res["ok"])
                self.assertIn("WINDOW_NOT_FOUND", bad_res["error"])
                self.assertEqual(real_svc.companion.mode, "passive")

                ok_res = real_svc.companion.set_mode(
                    {"mode": "watch", "windowMatch": "PotPlayer", "enableAudio": False, "startLoop": False}
                )
                self.assertTrue(ok_res["ok"])
                self.assertEqual(ok_res["lockedHwnd"], 1001)
                self.assertEqual(real_svc.companion.mode, "watch")
            finally:
                real_svc.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.DATA_ROOT = orig_dr

        # 3) Static checks: eager startup on load, unexpected-exit auto-restart, hotkey warning, README uninstall order
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        for sym in [
            "void side.startInBackground('plugin-load')",
            "_scheduleAutoRestart",
            "急停热键不可用",
            "side.stop({ permanent: true })",
        ]:
            self.assertIn(sym, host_txt, f"Missing expected v0.16.13 symbol in host.js: {sym}")

        with open(os.path.join(REPO_ROOT, "README.md"), "r", encoding="utf-8") as f:
            rm_txt = f.read()
        u_idx = rm_txt.find("## 卸载")
        self.assertNotEqual(u_idx, -1)
        u_sec = rm_txt[u_idx : u_idx + 400]
        idx_remove_profile = u_sec.find("先从 profile 移除")
        idx_delete_dir = u_sec.find("再删除")
        self.assertTrue(idx_remove_profile != -1 and idx_delete_dir != -1 and idx_remove_profile < idx_delete_dir)



    def test_18_v01614_estop_persistence_crash_reload_chinese_err_audio_fast_and_block_diff(self):
        # 1) V3i: F12 e-stop persists to <dataDir>/emergency_stop.json, survives crash/restart,
        #    blocks game_act & vision_action with Chinese prompt, and only clears via userInitiated reset!
        orig_vs, orig_lw, orig_dr = omnivisiond.virtual_screen, omnivisiond.list_windows, omnivisiond.DATA_ROOT
        try:
            v3i_dir = os.path.join(self.tmp.name, "v3i_data")
            v3i_frames = os.path.join(v3i_dir, "frames")
            os.makedirs(v3i_frames, exist_ok=True)
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: []
            omnivisiond.DATA_ROOT = v3i_dir

            class _Args:
                port = 0
                data_dir = v3i_dir
                frames_dir = v3i_frames
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"
                allow_cloud = False
                auth_token = "v1614_test_token_0123456789abcdef0123456789"

            # Boot #1: trigger F12 e-stop -> persists marker file
            svc1 = omnivisiond.Service(_Args())
            try:
                es = svc1.companion.driver.trigger_emergency_stop("F12_HOTKEY")
                self.assertTrue(es["ok"])
                self.assertTrue(es["persisted"])
                estop_file = os.path.join(v3i_dir, "emergency_stop.json")
                self.assertTrue(os.path.isfile(estop_file))
            finally:
                svc1.companion.close()

            # Boot #2 (simulating crash + respawn with SAME dataDir): MUST boot already emergency-stopped!
            svc2 = omnivisiond.Service(_Args())
            try:
                self.assertTrue(svc2.companion.driver.emergency_stop_event.is_set())
                self.assertTrue(svc2.companion.status()["driver"]["emergencyStopped"])
                self.assertTrue(svc2.companion.status()["driver"]["estopPersisted"])

                # Both companion_game_act and vision_action MUST be blocked with Chinese reset guidance!
                g_res = svc2.companion.game_act({"action": "tap", "key": "w", "dryRun": True})
                self.assertFalse(g_res["ok"])
                self.assertIn("EMERGENCY_STOPPED", g_res["error"])
                self.assertIn("请用户执行 /omnivision reset", g_res["error"])
                self.assertNotIn("call reset_stop", g_res["error"])

                a_res = svc2.act({"action": "key", "key": "shift"})
                self.assertFalse(a_res["ok"])
                self.assertIn("EMERGENCY_STOPPED", a_res["error"])
                self.assertIn("请用户执行 /omnivision reset", a_res["error"])

                # Model reset_stop (without userInitiated=True) MUST fail & keep file!
                r_bad = svc2.companion.game_act({"action": "reset_stop"})
                self.assertFalse(r_bad["ok"])
                self.assertTrue(os.path.isfile(estop_file))

                # User reset_stop (userInitiated=True) MUST clear file and unlock!
                r_ok = svc2.companion.game_act({"action": "reset_stop", "userInitiated": True})
                self.assertTrue(r_ok["ok"])
                self.assertFalse(svc2.companion.driver.emergency_stop_event.is_set())
                self.assertFalse(os.path.isfile(estop_file))
            finally:
                svc2.companion.close()

            # Boot #3 after user reset: MUST start unlocked!
            svc3 = omnivisiond.Service(_Args())
            try:
                self.assertFalse(svc3.companion.driver.emergency_stop_event.is_set())
            finally:
                svc3.companion.close()

            # Boot #4 with corrupt emergency_stop.json: MUST fail-closed (emergencyStopped=True)!
            with open(os.path.join(v3i_dir, "emergency_stop.json"), "w", encoding="utf-8") as f:
                f.write("{corrupt-json")
            svc4 = omnivisiond.Service(_Args())
            try:
                self.assertTrue(svc4.companion.driver.emergency_stop_event.is_set())
            finally:
                svc4.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.DATA_ROOT = orig_dr

        # 2) Missing SenseVoice: _init_asr MUST pass local_files_only=True to WhisperModel and fast-degrade to vad-only!
        import time
        from companion import audio as aud_mod

        orig_wm = aud_mod.WhisperModel
        orig_so = aud_mod.sherpa_onnx
        seen_kwargs = []
        try:
            def _spy_whisper(name, **kw):
                seen_kwargs.append((name, kw))
                raise FileNotFoundError("no local cache")

            aud_mod.WhisperModel = _spy_whisper
            aud_mod.sherpa_onnx = None
            os.environ.pop("OMNIVISION_WHISPER_ALLOW_DOWNLOAD", None)
            listener = SystemAudioListener(data_dir=os.path.join(self.tmp.name, "empty_audio_dir"))
            t0 = time.perf_counter()
            eng = listener._init_asr()
            elapsed = time.perf_counter() - t0
            self.assertEqual(eng, "vad-only")
            self.assertLess(elapsed, 1.0)
            self.assertTrue(all(kw.get("local_files_only") is True for _, kw in seen_kwargs))
        finally:
            aud_mod.WhisperModel = orig_wm
            aud_mod.sherpa_onnx = orig_so

        # 3) Localized block diff detects small-region edits (e.g. Notepad typing / subtitles) where global mean < 4.5!
        sensor = VisionSensor(frames_dir=self.frames_dir)
        base_arr = np.full((360, 640, 3), 245, dtype=np.uint8)
        changed_arr = base_arr.copy()
        # Paint a small 80x45 dark block (~1.5% of window -> global mean diff ~3.3 < 4.5, but local block diff >> 18)
        changed_arr[100:145, 80:160] = 20
        ok0, _ = sensor.is_scene_changed(Image.fromarray(base_arr), threshold=4.5)
        ok1, score1 = sensor.is_scene_changed(Image.fromarray(changed_arr), threshold=4.5)
        self.assertTrue(ok0)
        self.assertTrue(ok1, f"Small localized change should trigger via block diff, got score={score1}")
        self.assertLess(sensor.last_diff, 4.5)
        self.assertGreaterEqual(sensor.last_block_diff, 18.0)

        # 4) Static verification: no English `call reset_stop` remains; host.js syncs e-stop on boot & responses
        with open(os.path.join(REPO_ROOT, "plugin", "sidecar", "companion", "driver.py"), "r", encoding="utf-8") as f:
            drv_txt = f.read()
        self.assertNotIn("call reset_stop before resuming game input", drv_txt)
        self.assertIn("请用户执行 /omnivision reset", drv_txt)

        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()
        for sym in [
            "function syncEmergencyStateFromData(",
            "side.onBoot = async (s, info) =>",
            "this.bootEmergencyStopped = info.emergencyStopped === true",
            "syncEmergencyStateFromData(d)",
        ]:
            self.assertIn(sym, host_txt, f"Missing expected v0.16.14 symbol in host.js: {sym}")



    def test_19_v01615_v3j_monotonic_estop_sync_and_boot_push_invariants(self):
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()

        # 1) syncEmergencyStateFromData MUST NEVER clear companion.emergencyStopped on sidecar false
        idx_sync = host_txt.find("function syncEmergencyStateFromData(d)")
        self.assertNotEqual(idx_sync, -1)
        sync_slice = host_txt[idx_sync : idx_sync + 600]
        self.assertNotIn("companion.emergencyStopped = false", sync_slice)
        self.assertIn("reconcileEmergencyState(companion.emergencyStopped, d)", sync_slice)
        self.assertIn("pushHostEstopAsync(", sync_slice)

        # 2) Sidecar.ensure() checks `if (this.starting) return this.starting` BEFORE `if (this.port ...)`
        idx_ens = host_txt.find("async ensure() {")
        self.assertNotEqual(idx_ens, -1)
        ens_slice = host_txt[idx_ens : idx_ens + 300]
        self.assertLess(ens_slice.find("if (this.starting)"), ens_slice.find("if (this.port"))

        # 3) Sidecar._start() awaits onBoot unconditionally on every boot (bootCount >= 1) and pushes estop if host stopped
        for sym in [
            "export function reconcileEmergencyState(",
            "await this.onBoot(this, info)",
            "SYNC_HOST_ESTOP_ON_BOOT",
            "side.onBoot = async (s, info) =>",
        ]:
            self.assertIn(sym, host_txt, f"Missing v0.16.15 V3j symbol: {sym}")

        # 4) Only /omnivision reset sets companion.emergencyStopped = false (exact occurrence count check: 1!)
        clear_hits = [
            (i + 1, line.strip())
            for i, line in enumerate(host_txt.splitlines())
            if "companion.emergencyStopped = false" in line
        ]
        self.assertEqual(len(clear_hits), 1, f"Expected exactly 1 place clearing companion.emergencyStopped (/omnivision reset), found: {clear_hits}")

        # 5) Verify test_host_syntax.mjs covers reconcileEmergencyState & down-state estop latch
        with open(os.path.join(REPO_ROOT, "tests", "test_host_syntax.mjs"), "r", encoding="utf-8") as f:
            mjs_txt = f.read()
        self.assertIn("reconcileEmergencyState", mjs_txt)
        self.assertIn("V3J_UNIT_DOWN", mjs_txt)



    def test_20_v01616_no_input_retry_host_estop_persist_speak_desc_and_doc_versions(self):
        with open(os.path.join(REPO_ROOT, "plugin", "host.js"), "r", encoding="utf-8") as f:
            host_txt = f.read()

        # 1) Input calls disable auto-retry and report "是否已执行未知，先看屏幕"; emergency_stop keeps retry
        for sym in [
            "export function shouldRetrySidecarCall(",
            "const allowRetry = shouldRetrySidecarCall(path, body, opts)",
            "retryOnNetErr: false",
            "retryOnNetErr: true",
            "是否已执行未知，先看屏幕",
            "executionUnknown: true",
            "export function readPersistedEmergencyStop(",
            "export function writePersistedEmergencyStop(",
            "export function clearPersistedEmergencyStop(",
            "const initialPersistedEstop = readPersistedEmergencyStop(estopFilePath)",
            "writePersistedEmergencyStop(estopFilePath,",
            "clearPersistedEmergencyStop(estopFilePath)",
        ]:
            self.assertIn(sym, host_txt, f"Missing expected v0.16.16 symbol in host.js: {sym}")

        # 2) companion_speak no longer claims danmaku push & forces danmaku: false
        sp_idx = host_txt.find("name: 'companion_speak'")
        self.assertNotEqual(sp_idx, -1)
        sp_slice = host_txt[sp_idx : sp_idx + 1200]
        self.assertIn("不推送屏幕弹幕层", sp_slice)
        self.assertNotIn("同步推送到屏幕鼠标穿透弹幕层", sp_slice)
        self.assertIn("danmaku: false", sp_slice)

        # 3) client.js diagnostics untouched (no selector guessing before console log)
        with open(os.path.join(REPO_ROOT, "plugin", "client.js"), "r", encoding="utf-8") as f:
            client_txt = f.read()
        self.assertIn("[OmniVision] client store & DOM diagnostics", client_txt)
        self.assertIn("OmniVision v0.17.12 伴侣底座", client_txt)

        # 4) install.ps1 end uninstall order: remove from profile BEFORE deleting directories!
        with open(os.path.join(REPO_ROOT, "install.ps1"), "r", encoding="utf-8-sig") as f:
            ps1_txt = f.read()
        tail = ps1_txt.splitlines()[-10:]
        tail_str = "\n".join(tail)
        idx_rm_pkg = tail_str.find("package.json")
        idx_del_dir = tail_str.find("再删除")
        self.assertTrue(idx_rm_pkg != -1 and idx_del_dir != -1 and idx_rm_pkg < idx_del_dir, f"install.ps1 uninstall order wrong: {tail_str}")

        # 5) Stale doc versions updated to v0.16.16
        for rel in ["VERSIONS.txt", "CLAUDE-TEST-GUIDE.md", "plugin/README.md", "README.md"]:
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as f:
                first_line = f.readline()
            self.assertIn("0.17.12", first_line, f"{rel} top line still stale: {first_line!r}")



    def test_21_v0179_gamepad_safety_parity_focus_estop_neutral_and_teardown(self):
        from companion.gamepad import SafeGamepadDriver

        drv = SafeGameDriver(dry_run=True)
        gp = SafeGamepadDriver(key_driver=drv, dry_run=True)
        # Spy low-level emitters & force non-dry emission path to verify safety locks!
        emitted = []
        gp._effective_dry = lambda o: False if o is False else True
        gp._emit_button = lambda btn, down, dry_run=False: emitted.append(("btn", btn, down, dry_run))
        gp._emit_stick = lambda st, x, y, dry_run=False: emitted.append(("stick", st, x, y, dry_run))
        gp._emit_trigger = lambda tr, val, dry_run=False: emitted.append(("trigger", tr, val, dry_run))

        # 1) Un-locked window MUST refuse real gamepad input (button / stick / trigger / sequence) with WINDOW_NOT_LOCKED!
        drv.lock_window(None, "")
        for fn in [
            lambda: gp.press_button("a", dry_run_override=False),
            lambda: gp.move_stick("left", 1.0, 0.0, dry_run_override=False),
            lambda: gp.pull_trigger("rt", 1.0, dry_run_override=False),
            lambda: gp.run_sequence([{"action": "button", "button": "a"}], dry_run_override=False),
        ]:
            emitted.clear()
            with self.assertRaises(RuntimeError) as ctx_nl:
                fn()
            self.assertIn("WINDOW_NOT_LOCKED", str(ctx_nl.exception))
            self.assertEqual(len(emitted), 0)

        # 2) Wrong foreground window MUST refuse with WINDOW_FOCUS_LOST!
        drv.lock_window(2002, "Soulslike")
        drv._foreground_override = 9999
        emitted.clear()
        with self.assertRaises(RuntimeError) as ctx_fl:
            gp.press_button("b", dry_run_override=False)
        self.assertIn("WINDOW_FOCUS_LOST", str(ctx_fl.exception))
        self.assertEqual(len(emitted), 0)

        # 3) Correct foreground window + mock _pad: verify emergency_stop zeroes sticks, triggers & releases buttons!
        class _FakeVX360:
            def __init__(self):
                self.lx = 0.0; self.ly = 0.0; self.rx = 0.0; self.ry = 0.0
                self.lt = 0.0; self.rt = 0.0; self.resets = 0; self.updates = 0
            def left_joystick_float(self, x_value_float=0.0, y_value_float=0.0):
                self.lx, self.ly = x_value_float, y_value_float
            def right_joystick_float(self, x_value_float=0.0, y_value_float=0.0):
                self.rx, self.ry = x_value_float, y_value_float
            def left_trigger_float(self, value_float=0.0):
                self.lt = value_float
            def right_trigger_float(self, value_float=0.0):
                self.rt = value_float
            def reset(self):
                self.resets += 1
            def update(self):
                self.updates += 1

        fake_pad = _FakeVX360()
        gp._pad = fake_pad
        gp.held_buttons.add("x")
        gp.left_stick = (0.8, -0.6)
        gp.right_stick = (-0.5, 0.5)
        gp.lt = 0.9
        gp.rt = 0.7
        fake_pad.lx, fake_pad.ly, fake_pad.lt, fake_pad.rt = 0.8, -0.6, 0.9, 0.7

        drv._foreground_override = 2002
        drv.on_emergency_stop = lambda _r: gp.reset_neutral()
        drv.trigger_emergency_stop("F12_TEST")
        self.assertEqual(gp.held_buttons, set())
        self.assertEqual(gp.left_stick, (0.0, 0.0))
        self.assertEqual(gp.right_stick, (0.0, 0.0))
        self.assertEqual((gp.lt, gp.rt), (0.0, 0.0))
        self.assertEqual((fake_pad.lx, fake_pad.ly, fake_pad.lt, fake_pad.rt), (0.0, 0.0, 0.0, 0.0))
        self.assertGreaterEqual(fake_pad.resets, 1)

        # 4) Emergency stop blocks gamepad input (even dryRun=True) until user reset
        with self.assertRaises(RuntimeError) as ctx_es:
            gp.press_button("a", dry_run_override=True)
        self.assertIn("EMERGENCY_STOPPED", str(ctx_es.exception))

        drv.reset_stop()
        # 5) DryRun clamping & sequence work cleanly; close() neutralizes & unplugs _pad
        r_btn = gp.press_button("b", duration_ms=9999, dry_run_override=True)
        self.assertTrue(r_btn["ok"] and r_btn["clamped"] and r_btn["durationMs"] == MAX_HOLD_MS)
        r_st = gp.move_stick("left", x=2.5, y=-3.0, duration_ms=100, dry_run_override=True)
        self.assertEqual((r_st["x"], r_st["y"]), (1.0, -1.0))
        r_tr = gp.pull_trigger("rt", value=1.8, duration_ms=100, dry_run_override=True)
        self.assertEqual(r_tr["value"], 1.0)
        gp.held_buttons.add("y")
        gp.close()
        self.assertIsNone(gp._pad)
        self.assertEqual(gp.held_buttons, set())

    def test_22_v0179_reflex_template_compound_and_preset_maker(self):
        from companion.gamepad import SafeGamepadDriver

        drv = SafeGameDriver(dry_run=True)
        gp = SafeGamepadDriver(key_driver=drv, dry_run=True)
        reflex = FastReflexEngine(driver=drv, presets_dir=self.tmp.name, gamepad=gp)

        tpl_dir = os.path.join(self.tmp.name, "templates")
        os.makedirs(tpl_dir, exist_ok=True)
        tpl_arr = np.zeros((30, 40, 3), dtype=np.uint8)
        tpl_arr[::2, ::2] = [255, 220, 40]
        tpl_arr[1::2, 1::2] = [40, 80, 240]
        Image.fromarray(tpl_arr).save(os.path.join(tpl_dir, "parry_icon.png"))

        preset_doc = {
            "name": "compound_test",
            "genre": "action",
            "fps": 30,
            "rules": [
                {
                    "id": "compound_parry",
                    "modes": ["normal"],
                    "condition": {
                        "all": [
                            {"type": "color_ratio", "roi": [0.0, 0.0, 0.2, 0.1], "rgbMin": [180, 0, 0], "rgbMax": [255, 60, 60], "operator": "lt", "threshold": 0.30},
                            {"type": "template_match", "roi": [0.4, 0.4, 0.25, 0.25], "template": "templates/parry_icon.png", "threshold": 0.85},
                        ]
                    },
                    "cooldownMs": 2000,
                    "action": {"type": "gamepad_button", "button": "x", "durationMs": 80},
                }
            ],
        }
        with open(os.path.join(self.tmp.name, "compound_test.json"), "w", encoding="utf-8") as f:
            json.dump(preset_doc, f)
        reflex.load_preset("compound_test")

        frame_no_icon = np.zeros((200, 400, 3), dtype=np.uint8)
        self.assertEqual(len(reflex.evaluate_once(Image.fromarray(frame_no_icon))), 0)

        frame_with_icon = frame_no_icon.copy()
        frame_with_icon[90:120, 180:220] = tpl_arr
        fired = reflex.evaluate_once(Image.fromarray(frame_with_icon))
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["result"]["button"], "x")

        # Emergency stop MUST block reflex evaluate_once immediately
        drv.trigger_emergency_stop("ESTOP_REFLEX")
        reflex._cooldowns.clear()
        self.assertEqual(len(reflex.evaluate_once(Image.fromarray(frame_with_icon))), 0)

        # Verify tools/preset_maker.py headless export + soulslike preset JSON
        tools_dir = os.path.join(REPO_ROOT, "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import preset_maker

        py_compile.compile(os.path.join(tools_dir, "preset_maker.py"), doraise=True)
        img_arr = np.zeros((300, 500, 3), dtype=np.uint8)
        img_arr[100:120, 50:150] = [30, 220, 40]
        shot_path = os.path.join(self.tmp.name, "game_shot.png")
        Image.fromarray(img_arr).save(shot_path)
        out_tpl = os.path.join(self.tmp.name, "my_tpl_preset.json")
        r2 = preset_maker.export_preset_headless(
            image_path=shot_path,
            pixel_rect=(50, 100, 100, 20),
            out_json=out_tpl,
            preset_name="MyTplIcon",
            rule_id="icon_seen",
            rule_type="template_match",
            gamepad_button="y",
            threshold=0.80,
        )
        self.assertTrue(r2["ok"])
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, r2["template"])))
        with open(os.path.join(REPO_ROOT, "presets", "games", "action_soulslike_gamepad.json"), "r", encoding="utf-8") as f:
            sp = json.load(f)
        self.assertIn("all", sp["rules"][0]["condition"])

    def test_23_v0179_vision_look_cache_invalidation_resize_and_force_bypass(self):
        orig_vs, orig_lw, orig_grab, orig_dr = (
            omnivisiond.virtual_screen,
            omnivisiond.list_windows,
            omnivisiond.grab,
            omnivisiond.DATA_ROOT,
        )
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 640, 360)
            omnivisiond.list_windows = lambda: []
            omnivisiond.DATA_ROOT = self.tmp.name

            # Create two images with SAME 9x8 dHash (both mostly uniform gradient) OR localized small text change!
            base_arr = np.zeros((360, 640, 3), dtype=np.uint8)
            for x in range(640):
                base_arr[:, x, :] = int(x * 200 / 640)
            edited_arr = base_arr.copy()
            # Paint a localized 64x32 high-contrast text/button change (small enough that 9x8 dHash can stay within hamming<=5)
            edited_arr[150:182, 260:324] = 255

            resized_arr = np.zeros((300, 500, 3), dtype=np.uint8)
            for x in range(500):
                resized_arr[:, x, :] = int(x * 200 / 500)

            cur_frame = [Image.fromarray(base_arr)]
            omnivisiond.grab = lambda region=None: cur_frame[0]

            class _SpyOcr:
                def __init__(self):
                    self.calls = []
                def run(self, img, force=False):
                    self.calls.append((img.size, force))
                    return [{"text": f"call_{len(self.calls)}", "box": [10, 10, 80, 20], "score": 0.99, "source": "ocr"}], {"ocrMs": 1.0, "cache": "full" if force else "boxes"}
                def cache_info(self):
                    return {"fullRuns": len(self.calls), "cacheHits": 0, "cacheMisses": 0, "hitRate": 0.0, "detLimit": 736, "entries": 0}

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"
                allow_cloud = False
                auth_token = "v179_cache_test_token_0123456789abcdef"

            svc = omnivisiond.Service(_Args())
            spy = _SpyOcr()
            svc.ocr = spy
            try:
                # 1) First call -> fresh parse
                r1 = svc.look({"region": "full", "saveFrame": False})
                self.assertFalse(r1["cached"])
                self.assertEqual(r1["elements"][0]["label"], "call_1")

                # 2) Identical screen -> cache hit (0 extra OCR calls)
                r2 = svc.look({"region": "full", "saveFrame": False})
                self.assertTrue(r2["cached"])
                self.assertEqual(len(spy.calls), 1)

                # 3) force=True on identical screen -> MUST bypass BOTH FrameCache AND pass force=True to OcrEngine!
                r3 = svc.look({"region": "full", "saveFrame": False, "force": True})
                self.assertFalse(r3["cached"])
                self.assertTrue(r3["forced"])
                self.assertEqual(len(spy.calls), 2)
                self.assertEqual(spy.calls[-1][1], True, "OcrEngine.run MUST receive force=True")

                # 4) Localized screen change -> MUST NOT return stale cached result!
                cur_frame[0] = Image.fromarray(edited_arr)
                r4 = svc.look({"region": "full", "saveFrame": False})
                self.assertFalse(r4["cached"], "Screen change MUST invalidate cache")
                self.assertEqual(len(spy.calls), 3)
                self.assertEqual(r4["elements"][0]["label"], "call_3")

                # 5) Window resize -> MUST NOT return old-size cached result!
                cur_frame[0] = Image.fromarray(resized_arr)
                r5 = svc.look({"region": "full", "saveFrame": False})
                self.assertFalse(r5["cached"], "Window resize MUST invalidate cache")
                self.assertEqual(len(spy.calls), 4)
            finally:
                svc.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.grab = orig_grab
            omnivisiond.DATA_ROOT = orig_dr

    def test_24_v0179_process_lifecycle_parent_death_stdin_eof_and_manual_degrade(self):
        import subprocess, time
        sidecar_py = os.path.join(REPO_ROOT, "plugin", "sidecar", "omnivisiond.py")
        data_dir = os.path.join(self.tmp.name, "proc_life")
        os.makedirs(data_dir, exist_ok=True)
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")

        # 1) Launch with --watch-stdin over real PIPE -> closing stdin MUST terminate sidecar cleanly!
        p_pipe = subprocess.Popen(
            [sys.executable, sidecar_py, "--port", "0", "--data-dir", data_dir, "--no-ocr", "--watch-stdin", "--parent-pid", str(os.getpid())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            def _parent_pid_of(pid: int) -> int | None:
                if os.name == "nt":
                    import ctypes
                    from ctypes import wintypes
                    TH32CS_SNAPPROCESS = 0x00000002
                    class PROCESSENTRY32W(ctypes.Structure):
                        _fields_ = [
                            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
                        ]
                    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
                    if not snap or snap == ctypes.c_void_p(-1).value:
                        return None
                    try:
                        pe = PROCESSENTRY32W()
                        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                        if k32.Process32FirstW(snap, ctypes.byref(pe)):
                            while True:
                                if int(pe.th32ProcessID) == int(pid):
                                    return int(pe.th32ParentProcessID)
                                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                                    break
                    finally:
                        k32.CloseHandle(snap)
                    return None
                try:
                    with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as sf:
                        rest = sf.read().rsplit(")", 1)[1].split()
                        return int(rest[1])
                except Exception:
                    return None

            boot_line = p_pipe.stdout.readline().decode("utf-8")
            boot = json.loads(boot_line)
            boot_pid = int(boot["pid"])
            is_same_or_child = (boot_pid == p_pipe.pid) or (_parent_pid_of(boot_pid) == p_pipe.pid)
            self.assertTrue(
                is_same_or_child,
                f"Expected boot pid {boot_pid} to equal launcher {p_pipe.pid} or have it as direct parent",
            )
            self.assertTrue(boot["watchdogs"]["stdin"])
            self.assertTrue(boot["watchdogs"]["parentPid"])
            # Close stdin pipe -> sidecar must exit on its own within 3s!
            p_pipe.stdin.close()
            rc = p_pipe.wait(timeout=5)
            self.assertEqual(rc, 0)
        finally:
            if p_pipe.poll() is None:
                p_pipe.kill()
                p_pipe.wait(timeout=5)
            for s in (p_pipe.stdin, p_pipe.stdout, p_pipe.stderr):
                try:
                    if s:
                        s.close()
                except Exception:
                    pass

        # 2) Manual / detached launch with DEVNULL (NOT a pipe!) + --watch-stdin MUST degrade gracefully & stay alive!
        p_manual = subprocess.Popen(
            [sys.executable, sidecar_py, "--port", "0", "--data-dir", data_dir, "--no-ocr", "--watch-stdin"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            boot_line2 = p_manual.stdout.readline().decode("utf-8")
            boot2 = json.loads(boot_line2)
            self.assertFalse(boot2["watchdogs"]["stdin"], "Non-pipe stdin MUST degrade gracefully, not activate stdin exit")
            time.sleep(0.4)
            self.assertIsNone(p_manual.poll(), "Manual launch must NOT self-terminate on DEVNULL stdin!")
        finally:
            p_manual.terminate()
            p_manual.wait(timeout=5)
            for s in (p_manual.stdout, p_manual.stderr):
                try:
                    if s:
                        s.close()
                except Exception:
                    pass

        # 3) Parent process death watchdog: spawn short-lived dummy parent, pass its PID -> sidecar MUST exit after parent dies!
        dummy_parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.4)"])
        p_orphan = subprocess.Popen(
            [sys.executable, sidecar_py, "--port", "0", "--data-dir", data_dir, "--no-ocr", "--parent-pid", str(dummy_parent.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            boot_line3 = p_orphan.stdout.readline().decode("utf-8")
            boot3 = json.loads(boot_line3)
            self.assertTrue(boot3["watchdogs"]["parentPid"])
            dummy_parent.wait(timeout=5)
            rc3 = p_orphan.wait(timeout=5)
            self.assertEqual(rc3, 0, "Sidecar MUST exit automatically once parent PID terminates")
        finally:
            if p_orphan.poll() is None:
                p_orphan.kill()
                p_orphan.wait(timeout=5)
            for s in (p_orphan.stdout, p_orphan.stderr):
                try:
                    if s:
                        s.close()
                except Exception:
                    pass

        # 4) V7a: Broken stderr pipe MUST NOT block watchdog cleanup or exit!
        p_bpipe = subprocess.Popen(
            [sys.executable, sidecar_py, "--port", "0", "--data-dir", data_dir, "--no-ocr", "--watch-stdin", "--parent-pid", str(os.getpid())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            boot_bp = json.loads(p_bpipe.stdout.readline().decode("utf-8"))
            self.assertTrue(boot_bp["watchdogs"]["stdin"])
            # Break stderr pipe first, then close stdin pipe -> sidecar MUST still exit cleanly with rc=0!
            p_bpipe.stderr.close()
            p_bpipe.stdin.close()
            rc_bp = p_bpipe.wait(timeout=5)
            self.assertEqual(rc_bp, 0, "Broken stderr pipe must not prevent clean watchdog exit")
        finally:
            if p_bpipe.poll() is None:
                p_bpipe.kill()
                p_bpipe.wait(timeout=5)
            for s in (p_bpipe.stdin, p_bpipe.stdout, p_bpipe.stderr):
                try:
                    if s and not s.closed:
                        s.close()
                except Exception:
                    pass

    def test_25_v0179_http_gamepad_route_and_baseline_01616_preservation(self):
        # Verify HTTP /companion/gamepad/act enforces auth, e-stop & rejects model reset_stop
        orig_vs, orig_lw, orig_grab, orig_svc, orig_dr = (
            omnivisiond.virtual_screen,
            omnivisiond.list_windows,
            omnivisiond.grab,
            omnivisiond.SERVICE,
            omnivisiond.DATA_ROOT,
        )
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 1920, 1080)
            omnivisiond.list_windows = lambda: []
            omnivisiond.grab = lambda region=None: Image.fromarray(np.zeros((100, 100, 3), dtype=np.uint8))
            omnivisiond.DATA_ROOT = self.tmp.name

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"
                allow_cloud = False
                auth_token = "v179_gp_http_token_0123456789abcdef"

            os.environ["OMNIVISION_DRY_RUN"] = "1"
            omnivisiond.SERVICE = omnivisiond.Service(_Args())
            srv = ThreadingHTTPServer(("127.0.0.1", 0), omnivisiond.Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            tok = omnivisiond.SERVICE.auth_token

            def req(method, path, body=None, auth=True):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {}
                if auth:
                    headers["Authorization"] = f"Bearer {tok}"
                if data is not None:
                    headers["Content-Type"] = "application/json"
                r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            try:
                self.assertEqual(req("GET", "/companion/gamepad/status", auth=False)[0], 401)
                self.assertEqual(req("POST", "/companion/gamepad/act", {"action": "button", "button": "a"}, auth=False)[0], 401)
                self.assertTrue(req("GET", "/companion/gamepad/status")[1]["ok"])
                self.assertTrue(req("POST", "/companion/gamepad/act", {"action": "button", "button": "x", "dryRun": True})[1]["ok"])
                # Emergency stop via gamepad blocks BOTH gamepad AND keyboard, and gamepad reset_stop is refused!
                self.assertTrue(req("POST", "/companion/gamepad/act", {"action": "emergency_stop"})[1]["ok"])
                self.assertFalse(req("POST", "/companion/gamepad/act", {"action": "button", "button": "a", "dryRun": True})[1]["ok"])
                self.assertFalse(req("POST", "/companion/game/act", {"action": "tap", "key": "w", "dryRun": True})[1]["ok"])
                rs_gp = req("POST", "/companion/gamepad/act", {"action": "reset_stop"})[1]
                self.assertFalse(rs_gp["ok"])
                self.assertIn("RESET_STOP_USER_ONLY", rs_gp["error"])
                self.assertTrue(req("POST", "/companion/game/act", {"action": "reset_stop", "userInitiated": True})[1]["ok"])
            finally:
                srv.shutdown()
                srv.server_close()
                omnivisiond.SERVICE.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.grab = orig_grab
            omnivisiond.SERVICE = orig_svc
            omnivisiond.DATA_ROOT = orig_dr

        # Verify install.ps1 -InstallGamepad is optional and does NOT install ViGEmBus, and docs mention EOL/archived
        with open(os.path.join(REPO_ROOT, "install.ps1"), "r", encoding="utf-8-sig") as f:
            ps1_txt = f.read()
        self.assertIn("[switch]$InstallGamepad", ps1_txt)
        self.assertIn("不会】自动下载或安装 ViGEmBus", ps1_txt)
        with open(os.path.join(REPO_ROOT, "README.md"), "r", encoding="utf-8") as f:
            rm_txt = f.read()
        self.assertIn("已归档停更", rm_txt)
        self.assertIn("0.8", rm_txt)
        self.assertIn("force: true", rm_txt)



    def test_26_v01710_freeze_then_release_blocks_concurrent_presses_and_fast_close(self):
        import time
        from companion.driver import SCAN_CODES
        from companion.gamepad import SafeGamepadDriver

        # 1) SafeGameDriver & SafeGamepadDriver freeze-then-release:
        #    Once close() freezes & releases, concurrent hold/click/gamepad/sequence/reflex calls MUST NOT emit any new down!
        drv = SafeGameDriver(dry_run=True)
        drv.dry_run = False
        drv.lock_window(4040, "TargetGame")
        drv._foreground_override = 4040
        drv._effective_dry = lambda o: False if o is False else bool(o)

        key_events = []
        gp_events = []
        drv._emit_key = lambda sc, key_up=False, dry_run=None: key_events.append(("up" if key_up else "down", sc))
        drv._emit_mouse = lambda dx=0, dy=0, flags=1, dry_run=None: key_events.append(("mouse", flags))

        gp = SafeGamepadDriver(key_driver=drv, dry_run=False)
        class _MockPad:
            def __init__(self): self.resets = 0
            def press_button(self, b): gp_events.append(("btn_down", b))
            def release_button(self, b): gp_events.append(("btn_up", b))
            def left_joystick_float(self, x_value_float=0.0, y_value_float=0.0): gp_events.append(("lstick", x_value_float, y_value_float))
            def right_joystick_float(self, x_value_float=0.0, y_value_float=0.0): gp_events.append(("rstick", x_value_float, y_value_float))
            def left_trigger_float(self, value_float=0.0): gp_events.append(("lt", value_float))
            def right_trigger_float(self, value_float=0.0): gp_events.append(("rt", value_float))
            def reset(self): self.resets += 1; gp_events.append(("reset",))
            def update(self): pass

        gp._pad = _MockPad()
        drv.held_scans.add(SCAN_CODES["w"])
        drv.held_mouse_buttons.add("left")
        gp.held_buttons.add("a")
        gp.left_stick = (0.7, 0.2)
        gp.rt = 0.8

        # Start concurrent attackers trying to press right as close() runs
        stop_attack = threading.Event()
        post_close_downs = []
        closed_marker = threading.Event()

        def _attacker():
            while not stop_attack.is_set():
                after = closed_marker.is_set()
                for op_fn in [
                    lambda: drv.hold_key("d", duration_ms=40, dry_run_override=False),
                    lambda: drv.mouse_click("right", hold_ms=40, dry_run_override=False),
                    lambda: gp.press_button("b", duration_ms=40, dry_run_override=False),
                    lambda: gp.move_stick("left", 1.0, 0.0, duration_ms=40, dry_run_override=False),
                    lambda: gp.pull_trigger("lt", 1.0, duration_ms=40, dry_run_override=False),
                ]:
                    try:
                        op_fn()
                        if after:
                            post_close_downs.append("unexpected-success")
                    except RuntimeError:
                        pass

        threads = [threading.Thread(target=_attacker, daemon=True) for _ in range(3)]
        for th in threads:
            th.start()
        time.sleep(0.02)

        # Freeze & release both drivers
        drv.close()
        gp.close()
        idx_key_after = len(key_events)
        idx_gp_after = len(gp_events)
        closed_marker.set()
        time.sleep(0.08)
        stop_attack.set()
        for th in threads:
            th.join(timeout=2.0)

        self.assertEqual(post_close_downs, [])
        self.assertEqual(drv.held_scans, set())
        self.assertEqual(drv.held_mouse_buttons, set())
        self.assertEqual(gp.held_buttons, set())
        self.assertIsNone(gp._pad)
        # ZERO new key_down / mouse_down / gamepad press events after close() completed!
        self.assertFalse(any(ev[0] == "down" for ev in key_events[idx_key_after:]))
        self.assertFalse(any(ev[0] in ("btn_down", "lstick", "rstick", "lt", "rt") and ev[-1] != 0.0 for ev in gp_events[idx_gp_after:]))

        # _ensure_pad MUST refuse rebuilding pad once closing!
        with self.assertRaises(RuntimeError) as ctx_reb:
            gp._ensure_pad(False)
        self.assertIn("GAMEPAD_CLOSING", str(ctx_reb.exception))

        # 2) CompanionManager.close() Phase 1 MUST release keys & gamepad BEFORE slow audio.stop()!
        svc = _DummyService(self.frames_dir)
        mgr = CompanionManager(svc, dry_run=True)
        order = []
        orig_dc, orig_gc, orig_as = mgr.driver.close, mgr.gamepad.close, mgr.audio.stop
        mgr.driver.close = lambda: (order.append("driver.close"), orig_dc())
        mgr.gamepad.close = lambda: (order.append("gamepad.close"), orig_gc())
        mgr.audio.stop = lambda: (order.append("audio.stop"), orig_as())
        mgr.close()
        self.assertLess(order.index("driver.close"), order.index("audio.stop"))
        self.assertLess(order.index("gamepad.close"), order.index("audio.stop"))

    def test_27_v01710_no_fake_success_without_vgamepad_keepalive_and_reflex_audit(self):
        from companion import gamepad as gp_mod

        orig_vg = gp_mod.vg
        try:
            gp_mod.vg = None  # Force missing vgamepad!
            svc = _DummyService(self.frames_dir)
            mgr = CompanionManager(svc, dry_run=False)
            mgr.driver.lock_window(5050, "TestGame")
            mgr.driver._foreground_override = 5050
            try:
                # 1) Omitted dryRun AND explicit dryRun=False MUST fail with VGAMEPAD_UNAVAILABLE (NEVER fake ok=True!)
                for payload in [
                    {"action": "button", "button": "a"},
                    {"action": "button", "button": "a", "dryRun": False},
                    {"action": "stick", "stick": "left", "x": 0.5, "y": 0.0, "dryRun": False},
                    {"action": "trigger", "trigger": "rt", "value": 1.0, "dryRun": False},
                    {"action": "sequence", "steps": [{"action": "button", "button": "a"}], "dryRun": False},
                ]:
                    r = mgr.gamepad_act(payload)
                    self.assertFalse(r["ok"], f"Expected VGAMEPAD_UNAVAILABLE for {payload}, got {r}")
                    self.assertIn("VGAMEPAD_UNAVAILABLE", r["error"])

                # 2) Explicit dryRun=True MUST still succeed!
                r_dry = mgr.gamepad_act({"action": "button", "button": "a", "dryRun": True})
                self.assertTrue(r_dry["ok"] and r_dry["dryRun"] is True)

                # 3) Keep-alive endpoints MUST work without vgamepad (never VGAMEPAD_UNAVAILABLE)!
                r_st = mgr.gamepad_act({"action": "status"})
                self.assertTrue(r_st["ok"] and r_st["vgamepadAvailable"] is False)
                r_neu = mgr.gamepad_act({"action": "reset"})
                self.assertTrue(r_neu["ok"] and r_neu["internal_reset"] is True and r_neu["device_reset"] is True)
                r_es = mgr.gamepad_act({"action": "emergency_stop", "reason": "NO_VG_KEEPALIVE"})
                self.assertTrue(r_es["ok"])
                mgr.driver.reset_stop()
                # Emergency stop cleared window lock; re-lock target window before testing missing-vgamepad reflex path
                mgr.driver.lock_window(5050, "TestGame")
                mgr.driver._foreground_override = 5050

                # 4) Reflex MUST NOT count refused/failed gamepad actions as executed!
                preset_path = os.path.join(self.tmp.name, "gp_fail_reflex.json")
                with open(preset_path, "w", encoding="utf-8") as f:
                    json.dump({
                        "name": "gp_fail_reflex",
                        "fps": 20,
                        "rules": [{
                            "id": "gp_dodge",
                            "modes": ["normal"],
                            "condition": {"type": "color_ratio", "roi": [0.0, 0.0, 1.0, 1.0], "rgbMin": [200, 0, 0], "rgbMax": [255, 50, 50], "operator": "gt", "threshold": 0.5},
                            "cooldownMs": 100,
                            "action": {"type": "gamepad_button", "button": "b", "durationMs": 60},
                        }],
                    }, f)
                rfx = FastReflexEngine(driver=mgr.driver, presets_dir=self.tmp.name, gamepad=mgr.gamepad)
                rfx.load_preset("gp_fail_reflex")
                red_img = Image.fromarray(np.full((100, 100, 3), [240, 10, 10], dtype=np.uint8))
                fired_live = rfx.evaluate_once(red_img, dry_run=False)
                self.assertEqual(len(fired_live), 0, "Refused gamepad action MUST NOT be recorded as executed")
                self.assertEqual(rfx.triggers, 0)
                self.assertIn("VGAMEPAD_UNAVAILABLE", rfx.last_error)

                # Dry-run reflex SHOULD succeed and increment triggers!
                rfx._cooldowns.clear()
                fired_dry = rfx.evaluate_once(red_img, dry_run=True)
                self.assertEqual(len(fired_dry), 1)
                self.assertEqual(rfx.triggers, 1)
            finally:
                mgr.close()
        finally:
            gp_mod.vg = orig_vg

    def test_28_v01710_gamepad_dual_reset_preserves_error_and_discards_broken_pad(self):
        from companion import gamepad as gp_mod

        svc = _DummyService(self.frames_dir)
        mgr = CompanionManager(svc, dry_run=False)
        mgr.driver.lock_window(6060, "ActionGame")
        mgr.driver._foreground_override = 6060
        try:
            # Case A: Send raises OSError; device reset SUCCEEDS -> preserves OSError, internal_reset=True, device_reset=True
            class _FailSendGoodResetPad:
                def __init__(self): self.reset_called = False
                def press_button(self, b): raise OSError("USB_PIPE_STALLED")
                def left_joystick_float(self, x_value_float=0.0, y_value_float=0.0): pass
                def right_joystick_float(self, x_value_float=0.0, y_value_float=0.0): pass
                def left_trigger_float(self, value_float=0.0): pass
                def right_trigger_float(self, value_float=0.0): pass
                def reset(self): self.reset_called = True
                def update(self): pass

            pad_a = _FailSendGoodResetPad()
            mgr.gamepad._pad = pad_a
            res_a = mgr.gamepad_act({"action": "button", "button": "x", "dryRun": False})
            self.assertFalse(res_a["ok"])
            self.assertIn("USB_PIPE_STALLED", res_a["error"])
            self.assertTrue(res_a["internal_reset"])
            self.assertTrue(res_a["device_reset"])
            self.assertIsNone(res_a["reset_error"])
            self.assertTrue(pad_a.reset_called)
            self.assertEqual(mgr.gamepad.held_buttons, set())

            # Case B: Send raises OSError AND device reset ALSO fails ->
            #   preserves ORIGINAL error ("DRIVER_IO_ERROR"), internal_reset=True, device_reset=False,
            #   reset_error populated, AND broken self._pad discarded (None)!
            class _FailBothPad:
                def left_joystick_float(self, x_value_float=0.0, y_value_float=0.0):
                    if x_value_float != 0.0:
                        raise OSError("DRIVER_IO_ERROR")
                    raise OSError("RESET_IO_FAILED")
                def right_joystick_float(self, x_value_float=0.0, y_value_float=0.0): pass
                def left_trigger_float(self, value_float=0.0): pass
                def right_trigger_float(self, value_float=0.0): pass
                def reset(self): raise OSError("RESET_IO_FAILED")
                def update(self): pass

            mgr.gamepad._pad = _FailBothPad()
            res_b = mgr.gamepad_act({"action": "stick", "stick": "left", "x": 0.9, "y": 0.0, "dryRun": False})
            self.assertFalse(res_b["ok"])
            self.assertIn("DRIVER_IO_ERROR", res_b["error"])
            self.assertTrue(res_b["internal_reset"])
            self.assertFalse(res_b["device_reset"])
            self.assertIn("RESET_IO_FAILED", str(res_b["reset_error"]))
            self.assertEqual(mgr.gamepad.left_stick, (0.0, 0.0))
            self.assertIsNone(mgr.gamepad._pad, "Broken pad handle MUST be discarded when device_reset fails")
        finally:
            mgr.close()

    def test_29_v01710_sem_cache_v8a_freshness_split_and_docs(self):
        from PIL import ImageDraw

        orig_vs, orig_lw, orig_grab, orig_dr, orig_llm = (
            omnivisiond.virtual_screen,
            omnivisiond.list_windows,
            omnivisiond.grab,
            omnivisiond.DATA_ROOT,
            omnivisiond.call_llm,
        )
        os.environ["DASHSCOPE_API_KEY"] = "sk-v1710-sem-cache-fake"
        try:
            omnivisiond.virtual_screen = lambda: (0, 0, 640, 360)
            omnivisiond.list_windows = lambda: []
            omnivisiond.DATA_ROOT = self.tmp.name

            def _make_text_page(lines: list[str], y_offset: int = 20) -> Image.Image:
                img = Image.new("RGB", (640, 360), (245, 245, 245))
                dr = ImageDraw.Draw(img)
                for idx, txt in enumerate(lines):
                    y = y_offset + idx * 24
                    # Draw distinct bold visual bars/text so 1/8 thumbnail accurately reflects line edits & shifts
                    dr.rectangle([24, y, 24 + min(580, len(txt) * 14), y + 14], fill=(20, 20, 20))
                    dr.text((28, y + 1), txt, fill=(240, 240, 240))
                return img

            base_lines = [f"LINE_{i:02d}_ALPHA_BETA" for i in range(12)]
            img_base = _make_text_page(base_lines, y_offset=20)
            lines_1chg = list(base_lines)
            lines_1chg[5] = "LINE_05_CHANGED_NOW_XYZ_99999999"
            img_1chg = _make_text_page(lines_1chg, y_offset=20)
            img_shift3 = _make_text_page(base_lines, y_offset=20 + 3 * 24)
            lines_8chg = [f"NEW_{i:02d}_UPDATED_CONTENT" if i < 8 else base_lines[i] for i in range(12)]
            img_8chg = _make_text_page(lines_8chg, y_offset=20)

            cur_img = [img_base]
            grab_calls = []
            def _spy_grab(region=None):
                grab_calls.append(region)
                return cur_img[0]
            omnivisiond.grab = _spy_grab

            llm_calls = []
            def _fake_cloud(prompt, b64, model, timeout=90.0):
                llm_calls.append(len(b64))
                return {}, {"content": f"ans_{len(llm_calls)}", "model": model, "usage": {}, "latencyMs": 1}
            omnivisiond.call_llm = _fake_cloud

            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 16
                no_ocr = True
                profile = "standard"
                allow_cloud = True
                auth_token = "v1710_sem_token_0123456789abcdef"

            svc = omnivisiond.Service(_Args())
            try:
                # --- Part A: sem_cache V8a-like scenarios (hit, 1-line edit, 3-line shift, 8-line edit, force=True) ---
                q = {"region": "full", "question": "读第6行", "backend": "cloud"}
                r1 = svc.understand(q)
                self.assertFalse(r1["cached"])
                self.assertEqual(r1["answer"], "ans_1")

                # Identical image -> sem_cache HIT (no extra LLM call)
                r2 = svc.understand(q)
                self.assertTrue(r2["cached"])
                self.assertEqual(len(llm_calls), 1)

                # 1-line change -> sem_cache MUST MISS!
                cur_img[0] = img_1chg
                r3 = svc.understand(q)
                self.assertFalse(r3["cached"], "1-line edit MUST invalidate sem_cache")
                self.assertEqual(len(llm_calls), 2)

                # 3-line downward shift -> sem_cache MUST MISS!
                cur_img[0] = img_shift3
                r4 = svc.understand(q)
                self.assertFalse(r4["cached"], "3-line shift MUST invalidate sem_cache")
                self.assertEqual(len(llm_calls), 3)

                # 8-line change -> sem_cache MUST MISS!
                cur_img[0] = img_8chg
                r5 = svc.understand(q)
                self.assertFalse(r5["cached"], "8-line edit MUST invalidate sem_cache")
                self.assertEqual(len(llm_calls), 4)

                # force=True on identical image -> MUST bypass sem_cache!
                r6 = svc.understand({**q, "force": True})
                self.assertFalse(r6["cached"], "force=True MUST bypass sem_cache")
                self.assertTrue(r6["forced"])
                self.assertEqual(len(llm_calls), 5)

                # --- Part B: Separate capture freshness verification (independent of sem_cache!) ---
                grab_before = len(grab_calls)
                cur_img[0] = Image.fromarray(np.full((360, 640, 3), 10, dtype=np.uint8))
                l1 = svc.look({"region": "full", "saveFrame": True})
                cur_img[0] = Image.fromarray(np.full((360, 640, 3), 230, dtype=np.uint8))
                l2 = svc.look({"region": "full", "saveFrame": True})
                self.assertEqual(len(grab_calls) - grab_before, 2, "Each look() MUST invoke fresh grab")
                self.assertFalse(l2["cached"])
                self.assertNotEqual(l1["frame"], l2["frame"])
                with Image.open(l1["frame"]) as im1, Image.open(l2["frame"]) as im2:
                    self.assertLess(float(np.asarray(im1).mean()), 30.0)
                    self.assertGreater(float(np.asarray(im2).mean()), 200.0)
            finally:
                svc.companion.close()
        finally:
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            omnivisiond.grab = orig_grab
            omnivisiond.DATA_ROOT = orig_dr
            omnivisiond.call_llm = orig_llm

        # --- Part C: Item 8 documentation & version checks ---
        for rel in ["README.md", "plugin/docs/DETAIL.md", "CHANGELOG.md", "VERSIONS.txt"]:
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as f:
                txt = f.read()
            self.assertIn("手柄真实输出未经 ViGEmBus 真机验证", txt, f"{rel} missing ViGEmBus unverified notice")
        for rel in ["README.md", "plugin/docs/DETAIL.md"]:
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as f:
                txt = f.read()
            self.assertIn("VGAMEPAD_UNAVAILABLE", txt)
            self.assertIn("遮挡", txt)


    def test_30_v01711_dxcam_concurrency_stress_and_close_drain(self):
        """v0.17.11 Task 1: concurrent DXcam grab/start/close stress, mid-grab close,
        in-lock frame copy, idempotent duck-typed close, and CompanionManager producer drain."""
        import time

        # --- Part A: Direct VisionSensor multi-round concurrent stress + mid-grab close ---
        total_grabs_done = 0
        total_reentries = 0
        total_close_overlaps = 0
        total_post_release_grabs = 0
        total_buffer_corruptions = 0

        class _StrictFakeDxCam:
            def __init__(self, hold_evt=None, entered_evt=None, grab_delay=0.0005, mode="release"):
                self._state_lock = threading.Lock()
                self._in_grab = 0
                self._released = False
                self.is_capturing = True
                self.stop_calls = 0
                self.release_calls = 0
                self.grab_calls = 0
                self.reentries = 0
                self.close_overlaps = 0
                self.post_release_grabs = 0
                self._hold_evt = hold_evt
                self._entered_evt = entered_evt
                self._grab_delay = grab_delay
                self._mode = mode
                # Shared mutable backing buffer to prove copy happens INSIDE _camera_lock
                self._shared_buf = np.full((32, 48, 3), 77, dtype=np.uint8)

            def grab(self, region=None):
                with self._state_lock:
                    if self._in_grab > 0:
                        self.reentries += 1
                    if self._released:
                        self.post_release_grabs += 1
                    self._in_grab += 1
                    self.grab_calls += 1
                    val = (self.grab_calls % 200) + 10
                try:
                    if self._entered_evt is not None:
                        self._entered_evt.set()
                    if self._hold_evt is not None:
                        self._hold_evt.wait(timeout=1.5)
                    elif self._grab_delay > 0:
                        time.sleep(self._grab_delay)
                    self._shared_buf.fill(val)
                    return self._shared_buf
                finally:
                    with self._state_lock:
                        self._in_grab -= 1

            def stop(self):
                with self._state_lock:
                    self.stop_calls += 1
                    self.is_capturing = False

            def release(self):
                with self._state_lock:
                    if self._in_grab > 0:
                        self.close_overlaps += 1
                    self._released = True
                    self.release_calls += 1
                    # Poison shared buffer upon release to detect any unlocked view returned earlier
                    self._shared_buf.fill(0)

        # A1: Deterministic mid-grab close (verify close() waits for in-flight grab() and releases once)
        entered_evt = threading.Event()
        hold_evt = threading.Event()
        cam_mid = _StrictFakeDxCam(hold_evt=hold_evt, entered_evt=entered_evt)
        sensor_mid = VisionSensor(frames_dir=self.frames_dir)
        sensor_mid._camera = cam_mid
        sensor_mid.backend = "dxcam"

        grab_out: list = []
        t_grab = threading.Thread(target=lambda: grab_out.append(sensor_mid.grab_region((0, 0, 48, 32))))
        t_grab.start()
        self.assertTrue(entered_evt.wait(timeout=2.0), "grab never entered fake DXcam")

        # Launch 4 concurrent close() callers while grab() is actively blocked inside cam.grab()
        close_threads = [threading.Thread(target=sensor_mid.close) for _ in range(4)]
        for ct in close_threads:
            ct.start()
        time.sleep(0.03)
        # While grab is still in-flight, close() MUST NOT have released cam yet!
        self.assertEqual(cam_mid.release_calls, 0, "close() released DXcam while grab() was still in flight!")
        self.assertTrue(sensor_mid._closing)
        # New grab during closing must be rejected immediately without entering cam.grab()
        self.assertIsNone(sensor_mid.grab_region((0, 0, 48, 32)))
        hold_evt.set()
        t_grab.join(timeout=2.0)
        for ct in close_threads:
            ct.join(timeout=2.0)

        self.assertEqual(len(grab_out), 1)
        self.assertIsNotNone(grab_out[0])
        # Verify returned PIL Image was copied BEFORE release() poisoned _shared_buf with 0
        self.assertGreater(float(np.asarray(grab_out[0]).mean()), 5.0)
        self.assertEqual(cam_mid.reentries, 0)
        self.assertEqual(cam_mid.close_overlaps, 0)
        self.assertEqual(cam_mid.post_release_grabs, 0)
        self.assertEqual(cam_mid.release_calls, 1)
        self.assertEqual(cam_mid.stop_calls, 1)
        self.assertIsNone(sensor_mid._camera)
        self.assertIsNone(sensor_mid.grab_region((0, 0, 48, 32), allow_fallback_on_none=True))

        # A2: 12-round multi-threaded stress (start/grab/close across 8 threads per round)
        for r in range(12):
            cam = _StrictFakeDxCam(grab_delay=0.0004)
            s = VisionSensor(frames_dir=self.frames_dir)
            s._camera = cam
            s.backend = "dxcam"
            errors: list[Exception] = []
            stop_workers = threading.Event()
            worker_grabs = [0]
            wg_lock = threading.Lock()

            def _worker(wid: int):
                try:
                    for k in range(45):
                        if stop_workers.is_set() and k > 25:
                            break
                        img = s.grab_region(
                            (0, 0, 48, 32) if (k % 2 == 0) else None,
                            allow_fallback_on_none=(k % 3 == 0),
                        )
                        if img is not None:
                            arr = np.asarray(img)
                            if float(arr.mean()) < 5.0:
                                raise AssertionError("buffer corruption detected across lock boundary")
                            with wg_lock:
                                worker_grabs[0] += 1
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            time.sleep(0.006 + (r % 4) * 0.002)
            # Trigger concurrent closes from 3 threads while grabbers are hammering
            c_threads = [threading.Thread(target=s.close) for _ in range(3)]
            for ct in c_threads:
                ct.start()
            for ct in c_threads:
                ct.join(timeout=3.0)
            stop_workers.set()
            for t in threads:
                t.join(timeout=3.0)

            self.assertEqual(errors, [], f"Round {r} worker errors: {errors}")
            self.assertEqual(cam.reentries, 0, f"Round {r} had concurrent grab re-entry")
            self.assertEqual(cam.close_overlaps, 0, f"Round {r} had grab/release overlap")
            self.assertEqual(cam.post_release_grabs, 0, f"Round {r} grabbed after release")
            self.assertEqual(cam.release_calls, 1, f"Round {r} release_calls != 1: {cam.release_calls}")
            self.assertTrue(s.status()["closed"])
            total_grabs_done += cam.grab_calls
            total_reentries += cam.reentries
            total_close_overlaps += cam.close_overlaps
            total_post_release_grabs += cam.post_release_grabs

        self.assertGreater(total_grabs_done, 50)
        self.assertEqual(total_reentries, 0)
        self.assertEqual(total_close_overlaps, 0)
        self.assertEqual(total_post_release_grabs, 0)
        self.assertEqual(total_buffer_corruptions, 0)

        # A3: Duck-typed cameras without release()/stop() must close cleanly without AttributeError
        class _CloseOnlyCam:
            def __init__(self):
                self.closed = 0
            def grab(self, region=None):
                return np.full((16, 16, 3), 50, dtype=np.uint8)
            def close(self):
                self.closed += 1

        class _BareCam:
            def grab(self, region=None):
                return np.full((16, 16, 3), 60, dtype=np.uint8)

        s_co = VisionSensor(frames_dir=self.frames_dir)
        co = _CloseOnlyCam()
        s_co._camera = co
        s_co.close()
        s_co.close()
        self.assertEqual(co.closed, 1)

        s_bare = VisionSensor(frames_dir=self.frames_dir)
        s_bare._camera = _BareCam()
        s_bare.close()
        self.assertTrue(s_bare._closed)

        # --- Part B: CompanionManager.close() drains companion loop + reflex + in-flight HTTP grab ---
        class _DrainFakeService:
            def __init__(self, data_dir: str, frames_dir: str):
                self.data_dir = data_dir
                self.frames_dir = frames_dir
                self.ocr = None
            def resolve(self, spec=None):
                return (0, 0, 80, 60)
            def save_frame(self, img, tag="frame"):
                p = os.path.join(self.frames_dir, f"{tag}_{int(time.time()*1000)}.jpg")
                img.save(p, format="JPEG")
                return p
            def maybe_prune_frames(self):
                return None

        svc = _DrainFakeService(self.tmp.name, self.frames_dir)
        mgr = CompanionManager(svc, dry_run=True)
        http_entered = threading.Event()
        http_release_gate = threading.Event()
        active_at_release: dict[str, int] = {}

        class _DrainAuditCam:
            def __init__(self):
                self.release_calls = 0
                self.grab_calls = 0
                self.reentries = 0
                self._in_grab = 0
                self._lock = threading.Lock()
                self._gate_used = False

            def grab(self, region=None):
                with self._lock:
                    if self._in_grab > 0:
                        self.reentries += 1
                    self._in_grab += 1
                    self.grab_calls += 1
                    use_gate = (region == (10, 10, 90, 70)) and not self._gate_used
                    if use_gate:
                        self._gate_used = True
                try:
                    if use_gate:
                        http_entered.set()
                        http_release_gate.wait(timeout=2.0)
                    return np.full((60, 80, 3), 120, dtype=np.uint8)
                finally:
                    with self._lock:
                        self._in_grab -= 1

            def release(self):
                active_at_release["worker_alive"] = 1 if (mgr._worker and mgr._worker.is_alive()) else 0
                active_at_release["reflex_alive"] = 1 if (mgr.reflex._thread and mgr.reflex._thread.is_alive()) else 0
                active_at_release["active_sensor_calls"] = mgr._active_sensor_calls
                self.release_calls += 1

        drain_cam = _DrainAuditCam()
        mgr.sensor._camera = drain_cam
        mgr.sensor.backend = "dxcam"

        # Start companion background loop + reflex thread
        res_mode = mgr.set_mode({
            "mode": "game_action",
            "windowMatch": "",
            "reflexPreset": "generic_hp_potion",
            "reflexDryRun": True,
            "startLoop": True,
        })
        self.assertTrue(res_mode["ok"])
        self.assertTrue(mgr.reflex.running)

        # Start an in-flight HTTP ocr_crop call that pauses inside cam.grab()
        ocr_out: list = []
        t_http = threading.Thread(
            target=lambda: ocr_out.append(mgr.ocr_crop({"rect": [10, 10, 80, 60], "scale": 1.0}))
        )
        t_http.start()
        self.assertTrue(http_entered.wait(timeout=2.0), "HTTP ocr_crop did not enter fake DXcam")

        # Trigger CompanionManager.close() concurrently from 2 threads while HTTP grab is in flight
        t_close1 = threading.Thread(target=mgr.close)
        t_close2 = threading.Thread(target=mgr.close)
        t_close1.start()
        t_close2.start()
        time.sleep(0.05)
        # DXcam MUST NOT be released while HTTP ocr_crop is still inside grab()!
        self.assertEqual(drain_cam.release_calls, 0, "CompanionManager.close() released DXcam before HTTP grab drained!")
        http_release_gate.set()
        t_http.join(timeout=3.0)
        t_close1.join(timeout=3.0)
        t_close2.join(timeout=3.0)

        self.assertEqual(drain_cam.release_calls, 1)
        self.assertEqual(drain_cam.reentries, 0)
        self.assertEqual(active_at_release.get("worker_alive"), 0)
        self.assertEqual(active_at_release.get("reflex_alive"), 0)
        self.assertEqual(active_at_release.get("active_sensor_calls"), 0)
        self.assertTrue(mgr.sensor._closed)

        # Post-close calls must be rejected without touching DXcam
        grabs_after_close = drain_cam.grab_calls
        r_ocr_post = mgr.ocr_crop({"rect": [10, 10, 80, 60]})
        self.assertFalse(r_ocr_post["ok"])
        self.assertIn("CLOSING", r_ocr_post["error"])
        r_sheet_post = mgr.capture_contact_sheet_now({})
        self.assertFalse(r_sheet_post["ok"])
        self.assertIn("CLOSING", r_sheet_post["error"])
        r_mode_post = mgr.set_mode({"mode": "watch", "startLoop": True})
        self.assertFalse(r_mode_post["ok"])
        self.assertEqual(drain_cam.grab_calls, grabs_after_close)
        print(
            f"[v0.17.11 stress_t30] rounds=12 threads=8 total_grabs={total_grabs_done} "
            f"reentries={total_reentries} close_overlaps={total_close_overlaps} "
            f"post_release_grabs={total_post_release_grabs} drain_release_calls={drain_cam.release_calls}",
            flush=True,
        )

    def test_31_v01711_vision_action_release_on_error_and_closing_freeze(self):
        """v0.17.11 Task 2: guaranteed LEFTUP/KEYUP on screenshot failure, mid-action exceptions,
        independent per-key release in finally, concurrent close, and _closing freeze gate."""
        import ctypes as _ctypes
        import types as _types

        class _FakeUser32:
            def __init__(self):
                self.lock = threading.Lock()
                self.mouse_events: list[int] = []
                self.key_events: list[tuple[int, bool]] = []
                self.unicode_events: list[tuple[int, bool]] = []
                self.cursor_moves: list[tuple[int, int]] = []
                self.fail_on_key_down: set[int] = set()
                self.fail_on_key_up: set[int] = set()
                self.fail_on_unicode_down: set[int] = set()
                self.on_mouse_down: Callable[[int], None] | None = None

            def SetCursorPos(self, x, y):
                with self.lock:
                    self.cursor_moves.append((int(x), int(y)))
                return 1

            def mouse_event(self, dwFlags, dx, dy, dwData, dwExtraInfo):
                fl = int(dwFlags)
                with self.lock:
                    self.mouse_events.append(fl)
                if fl in (0x0002, 0x0008) and callable(self.on_mouse_down):
                    self.on_mouse_down(fl)
                return 1

            def SendInput(self, nInputs, pInputs, cbSize):
                inp = _ctypes.cast(pInputs, _ctypes.POINTER(omnivisiond._INPUT)).contents
                ki = inp.union.ki
                flags = int(ki.dwFlags)
                is_up = bool(flags & omnivisiond.KEYEVENTF_KEYUP)
                if flags & omnivisiond.KEYEVENTF_UNICODE:
                    code = int(ki.wScan)
                    if not is_up and code in self.fail_on_unicode_down:
                        raise OSError(f"simulated unicode down error {code}")
                    with self.lock:
                        self.unicode_events.append((code, is_up))
                    return 1
                vk = int(ki.wVk)
                if not is_up and vk in self.fail_on_key_down:
                    raise OSError(f"simulated key down error {vk}")
                if is_up and vk in self.fail_on_key_up:
                    raise OSError(f"simulated key up error {vk}")
                with self.lock:
                    self.key_events.append((vk, is_up))
                return 1

            def count_mouse(self, flag: int) -> int:
                with self.lock:
                    return sum(1 for f in self.mouse_events if f == flag)

            def reset(self):
                with self.lock:
                    self.mouse_events.clear()
                    self.key_events.clear()
                    self.unicode_events.clear()
                    self.cursor_moves.clear()
                self.fail_on_key_down.clear()
                self.fail_on_key_up.clear()
                self.fail_on_unicode_down.clear()
                self.on_mouse_down = None

        fake_u32 = _FakeUser32()
        fake_windll = _types.SimpleNamespace(user32=fake_u32)

        orig_has_windll = hasattr(_ctypes, "windll")
        orig_windll = getattr(_ctypes, "windll", None)
        orig_grab = omnivisiond.grab
        orig_vs = omnivisiond.virtual_screen
        orig_lw = omnivisiond.list_windows
        orig_dr = omnivisiond.DATA_ROOT
        orig_sleep = omnivisiond.time.sleep
        orig_svc_global = omnivisiond.SERVICE

        def _make_svc():
            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 8
                no_ocr = True
                profile = "standard"
                allow_cloud = False
                auth_token = "v1711_act_token_0123456789abcdef"

            return omnivisiond.Service(_Args())

        try:
            _ctypes.windll = fake_windll
            omnivisiond.DATA_ROOT = self.tmp.name
            omnivisiond.virtual_screen = lambda: (0, 0, 1280, 720)
            omnivisiond.list_windows = lambda: []
            omnivisiond.time.sleep = lambda s: orig_sleep(min(float(s), 0.002))

            # --- Case 1: Screenshot failure AFTER LEFTDOWN in vision_action click ---
            svc = _make_svc()
            try:
                grab_seq = [0]
                def _grab_fail_on_during(region=None):
                    grab_seq[0] += 1
                    if grab_seq[0] == 3:  # 1=before, 2=ref, 3=during_img while left button is held!
                        raise RuntimeError("simulated screenshot failure during LEFTDOWN")
                    return Image.new("RGB", (1280, 720), (30, 30, 30))

                omnivisiond.grab = _grab_fail_on_during
                res = svc.act({"action": "click", "x": 200, "y": 150, "verify": "auto", "waitMs": 0})
                self.assertFalse(res["ok"])
                self.assertIn("simulated screenshot failure during LEFTDOWN", res["error"])
                self.assertEqual(fake_u32.count_mouse(0x0002), 1, "LEFTDOWN should fire once")
                self.assertEqual(fake_u32.count_mouse(0x0004), 1, "LEFTUP MUST fire even when during_img grab fails!")
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)
            finally:
                svc.companion.close()

            # --- Case 2: Mid-action exception interruption (click, click_at single/double/right, send_keys, send_unicode) ---
            fake_u32.reset()
            svc = _make_svc()
            try:
                omnivisiond.grab = lambda region=None: Image.new("RGB", (1280, 720), (40, 40, 40))

                # 2a) vision_action click interrupted in sleep(0.08) after LEFTDOWN
                def _sleep_fail_click(s):
                    if abs(float(s) - 0.08) < 1e-6:
                        raise RuntimeError("simulated interrupt during click hold")
                    orig_sleep(0.001)

                omnivisiond.time.sleep = _sleep_fail_click
                r_int = svc.act({"action": "click", "x": 120, "y": 120, "verify": "none", "waitMs": 0})
                self.assertFalse(r_int["ok"])
                self.assertEqual(fake_u32.count_mouse(0x0002), 1)
                self.assertEqual(fake_u32.count_mouse(0x0004), 1)
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)

                # 2b) click_at double=True interrupted during 2nd click hold -> both clicks balanced (2 DOWN, 2 UP)
                fake_u32.reset()
                hold_hits = [0]
                def _sleep_fail_2nd_click(s):
                    if abs(float(s) - 0.03) < 1e-6:
                        hold_hits[0] += 1
                        if hold_hits[0] == 2:
                            raise RuntimeError("simulated interrupt on 2nd click of double_click")
                    orig_sleep(0.001)

                omnivisiond.time.sleep = _sleep_fail_2nd_click
                with self.assertRaises(RuntimeError):
                    omnivisiond.click_at(150, 160, "left", double=True, driver=svc.companion.driver)
                self.assertEqual(fake_u32.count_mouse(0x0002), 2)
                self.assertEqual(fake_u32.count_mouse(0x0004), 2)
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)

                # 2c) click_at right button interrupted in hold -> 1 RIGHTDOWN, 1 RIGHTUP
                fake_u32.reset()
                def _sleep_fail_right(s):
                    if abs(float(s) - 0.03) < 1e-6:
                        raise RuntimeError("simulated interrupt on right_click")
                    orig_sleep(0.001)

                omnivisiond.time.sleep = _sleep_fail_right
                with self.assertRaises(RuntimeError):
                    omnivisiond.click_at(150, 160, "right", double=False, driver=svc.companion.driver)
                self.assertEqual(fake_u32.count_mouse(0x0008), 1)
                self.assertEqual(fake_u32.count_mouse(0x0010), 1)
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)

                # 2d) send_keys("ctrl+shift+s"): failure pressing 3rd key ('S') -> ctrl & shift BOTH released in LIFO
                fake_u32.reset()
                omnivisiond.time.sleep = lambda s: orig_sleep(0.001)
                fake_u32.fail_on_key_down.add(ord("S"))
                with self.assertRaises(OSError):
                    omnivisiond.send_keys("ctrl+shift+s", driver=svc.companion.driver)
                self.assertEqual(
                    fake_u32.key_events,
                    [
                        (omnivisiond.VK["ctrl"], False),
                        (omnivisiond.VK["shift"], False),
                        (omnivisiond.VK["shift"], True),
                        (omnivisiond.VK["ctrl"], True),
                    ],
                )
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)

                # 2e) send_keys("ctrl+shift+s"): persistent 'shift' KEYUP failure -> 'ctrl' MUST STILL release,
                # 'shift' registration MUST NOT be dropped silently (estop triggered + preserved for release_all)!
                fake_u32.reset()
                fake_u32.fail_on_key_up.add(omnivisiond.VK["shift"])
                omnivisiond.send_keys("ctrl+shift+s", driver=svc.companion.driver)
                downs = [vk for vk, is_up in fake_u32.key_events if not is_up]
                ups = [vk for vk, is_up in fake_u32.key_events if is_up]
                self.assertEqual(downs, [omnivisiond.VK["ctrl"], omnivisiond.VK["shift"], ord("S")])
                self.assertIn(ord("S"), ups)
                self.assertIn(omnivisiond.VK["ctrl"], ups, "Failure releasing shift MUST NOT block releasing ctrl!")
                self.assertTrue(svc.companion.driver.emergency_stop_event.is_set(), "Persistent KEYUP failure must trigger estop fallback")
                self.assertEqual(len(svc.companion.driver._ext_holds), 1, "Failed shift hold must stay registered for retry")
                # Once fault clears, release_all() MUST recover and release shift
                fake_u32.fail_on_key_up.clear()
                svc.companion.driver.release_all()
                ups_after = [vk for vk, is_up in fake_u32.key_events if is_up]
                self.assertIn(omnivisiond.VK["shift"], ups_after, "release_all() must release preserved shift hold")
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)
                svc.companion.driver.reset_stop()

                # 2f) send_unicode("AB"): failure on 2nd char down -> 1st char already paired down+up
                fake_u32.reset()
                fake_u32.fail_on_unicode_down.add(ord("B"))
                with self.assertRaises(OSError):
                    omnivisiond.send_unicode("AB", driver=svc.companion.driver)
                self.assertEqual(fake_u32.unicode_events, [(ord("A"), False), (ord("A"), True)])
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)
            finally:
                svc.companion.close()

            # --- Case 3: Concurrent close() during active click & combo + closing freeze rejection ---
            fake_u32.reset()
            omnivisiond.time.sleep = lambda s: orig_sleep(min(float(s), 0.002))
            svc = _make_svc()
            try:
                in_during_grab = threading.Event()
                release_grab = threading.Event()
                g_cnt = [0]

                def _blocking_grab(region=None):
                    g_cnt[0] += 1
                    if g_cnt[0] == 3:
                        in_during_grab.set()
                        release_grab.wait(timeout=2.0)
                    return Image.new("RGB", (1280, 720), (50, 50, 50))

                omnivisiond.grab = _blocking_grab
                act_res: list = []
                t_click = threading.Thread(
                    target=lambda: act_res.append(svc.act({"action": "click", "x": 100, "y": 100, "verify": "auto", "waitMs": 0}))
                )
                t_click.start()
                self.assertTrue(in_during_grab.wait(timeout=2.0), "click did not reach during_img grab")
                # Left button is currently DOWN, not yet UP
                self.assertEqual(fake_u32.count_mouse(0x0002), 1)
                self.assertEqual(fake_u32.count_mouse(0x0004), 0)

                # Concurrent close() MUST immediately release LEFTUP and freeze new downs
                svc.companion.close()
                self.assertEqual(fake_u32.count_mouse(0x0004), 1, "close() must release held LEFTDOWN immediately")
                release_grab.set()
                t_click.join(timeout=2.0)
                # After finally runs, still exactly 1 DOWN and 1 UP (no stuck press, no double release)
                self.assertEqual(fake_u32.count_mouse(0x0002), 1)
                self.assertEqual(fake_u32.count_mouse(0x0004), 1)
                self.assertEqual(len(svc.companion.driver._ext_holds), 0)

                # Closing freeze MUST reject all new vision_action / click_at / send_keys / send_unicode calls
                fake_u32.reset()
                for payload in [
                    {"action": "click", "x": 100, "y": 100, "verify": "none", "waitMs": 0},
                    {"action": "double_click", "x": 100, "y": 100, "verify": "none", "waitMs": 0},
                    {"action": "right_click", "x": 100, "y": 100, "verify": "none", "waitMs": 0},
                    {"action": "type", "x": 100, "y": 100, "text": "hi", "verify": "none", "waitMs": 0},
                    {"action": "key", "key": "ctrl+s", "verify": "none", "waitMs": 0},
                    {"batch": [{"action": "click", "x": 100, "y": 100, "verify": "none"}]},
                ]:
                    rr = svc.act(payload)
                    self.assertFalse(rr["ok"], f"Closing must reject payload={payload}: {rr}")
                with self.assertRaises(RuntimeError):
                    omnivisiond.click_at(100, 100, driver=svc.companion.driver)
                with self.assertRaises(RuntimeError):
                    omnivisiond.send_keys("ctrl+s", driver=svc.companion.driver)
                with self.assertRaises(RuntimeError):
                    omnivisiond.send_unicode("abc", driver=svc.companion.driver)
                self.assertEqual(len(fake_u32.mouse_events), 0)
                self.assertEqual(len(fake_u32.key_events), 0)
                self.assertEqual(len(fake_u32.unicode_events), 0)
            finally:
                svc.companion.close()

            # --- Case 4: High-concurrency race stress between click_at/send_keys/send_unicode and driver.close() ---
            omnivisiond.time.sleep = lambda s: orig_sleep(0.0005)
            for rnd in range(25):
                fake_u32.reset()
                drv = SafeGameDriver(dry_run=True)
                start_bar = threading.Barrier(5)

                def _run_click(d=drv):
                    start_bar.wait()
                    try:
                        omnivisiond.click_at(100, 100, "left", double=True, driver=d)
                    except RuntimeError:
                        pass

                def _run_keys(d=drv):
                    start_bar.wait()
                    try:
                        omnivisiond.send_keys("ctrl+shift+s", driver=d)
                    except RuntimeError:
                        pass

                def _run_uni(d=drv):
                    start_bar.wait()
                    try:
                        omnivisiond.send_unicode("XY", driver=d)
                    except RuntimeError:
                        pass

                def _run_rclick(d=drv):
                    start_bar.wait()
                    try:
                        omnivisiond.click_at(120, 120, "right", double=False, driver=d)
                    except RuntimeError:
                        pass

                def _run_close(d=drv, delay=(rnd % 4) * 0.0005):
                    start_bar.wait()
                    if delay > 0:
                        orig_sleep(delay)
                    d.close()

                ts = [
                    threading.Thread(target=_run_click),
                    threading.Thread(target=_run_keys),
                    threading.Thread(target=_run_uni),
                    threading.Thread(target=_run_rclick),
                    threading.Thread(target=_run_close),
                ]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(timeout=3.0)

                # Every single down MUST have an exact matching up across all 25 race rounds!
                self.assertEqual(fake_u32.count_mouse(0x0002), fake_u32.count_mouse(0x0004), f"Round {rnd} LEFT mismatch")
                self.assertEqual(fake_u32.count_mouse(0x0008), fake_u32.count_mouse(0x0010), f"Round {rnd} RIGHT mismatch")
                key_bal: dict[int, int] = {}
                for vk, is_up in fake_u32.key_events:
                    key_bal[vk] = key_bal.get(vk, 0) + (-1 if is_up else 1)
                self.assertTrue(all(v == 0 for v in key_bal.values()), f"Round {rnd} unbalanced keys: {key_bal}")
                uni_bal: dict[int, int] = {}
                for c, is_up in fake_u32.unicode_events:
                    uni_bal[c] = uni_bal.get(c, 0) + (-1 if is_up else 1)
                self.assertTrue(all(v == 0 for v in uni_bal.values()), f"Round {rnd} unbalanced unicode: {uni_bal}")
                self.assertEqual(len(drv._ext_holds), 0)
            print(
                "[v0.17.11 release_t31] screenshot_fail=1/1 mid_exception=all_balanced "
                "independent_keyup=ok concurrent_close=1/1 race_rounds=25/25_balanced closing_freeze=0_downs",
                flush=True,
            )
        finally:
            omnivisiond.SERVICE = orig_svc_global
            omnivisiond.time.sleep = orig_sleep
            omnivisiond.grab = orig_grab
            omnivisiond.DATA_ROOT = orig_dr
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            if orig_has_windll:
                _ctypes.windll = orig_windll
            elif hasattr(_ctypes, "windll"):
                delattr(_ctypes, "windll")


    def test_32_v01712_singleton_dxcam_keyframes_lock_up_retry_and_estop(self):
        """v0.17.12: (1) _init_camera dual VisionSensor sharing singleton dxcam; (2) concurrent
        keyframes reads + clear_keyframes + lock audit; (3) up_fn transient & persistent failure
        recovery; (4) emergency_stop path for vision_action / click_at / send_keys / send_unicode."""
        import ast
        import ctypes as _ctypes
        import time
        import types as _types
        from collections import deque
        from companion import capture as cap_mod

        # --- Part 1: _init_camera via fake singleton dxcam with 2 concurrent VisionSensor instances ---
        class _SingletonDxCam:
            def __init__(self):
                self._lk = threading.Lock()
                self.in_grab = 0
                self.released = False
                self.is_capturing = True
                self.reenter = 0
                self.overlap = 0
                self.after_release = 0
                self.release_calls = 0
                self.grab_calls = 0

            def grab(self, region=None):
                with self._lk:
                    if self.in_grab > 0:
                        self.reenter += 1
                    if self.released:
                        self.after_release += 1
                    self.in_grab += 1
                    self.grab_calls += 1
                try:
                    time.sleep(0.001)
                    return np.full((24, 32, 3), 110, dtype=np.uint8)
                finally:
                    with self._lk:
                        self.in_grab -= 1

            def stop(self):
                self.is_capturing = False

            def release(self):
                with self._lk:
                    if self.in_grab > 0:
                        self.overlap += 1
                    self.released = True
                    self.release_calls += 1

        holder = {"cam": None}
        def _fake_create(*a, **k):
            if holder["cam"] is None or holder["cam"].released:
                holder["cam"] = _SingletonDxCam()
            return holder["cam"]

        orig_dxcam = cap_mod.dxcam
        orig_cap_os = cap_mod.os
        try:
            cap_mod.dxcam = _types.SimpleNamespace(create=_fake_create)
            cap_mod.os = _types.SimpleNamespace(name="nt", makedirs=orig_cap_os.makedirs, path=orig_cap_os.path)
            s1 = VisionSensor(frames_dir=self.frames_dir)
            s2 = VisionSensor(frames_dir=self.frames_dir)
        finally:
            cap_mod.dxcam = orig_dxcam
            cap_mod.os = orig_cap_os

        cam = holder["cam"]
        self.assertIsNotNone(cam)
        self.assertIs(s1._camera, cam)
        self.assertIs(s2._camera, cam)

        stop_evt = threading.Event()
        errs: list[Exception] = []
        def _grab_worker(sensor):
            try:
                while not stop_evt.is_set():
                    sensor.grab_region((0, 0, 32, 24))
            except Exception as exc:
                errs.append(exc)

        ts = [threading.Thread(target=_grab_worker, args=(s,)) for s in (s1, s2) for _ in range(3)]
        for t in ts:
            t.start()
        time.sleep(0.04)
        s1.close()
        # Closing s1 while s2 is still active MUST NOT release the shared singleton!
        self.assertEqual(cam.release_calls, 0, "Closing s1 must not release singleton still held by s2")
        time.sleep(0.04)
        stop_evt.set()
        for t in ts:
            t.join(timeout=3.0)
        s2.close()
        s2.close()  # idempotent
        self.assertEqual(errs, [])
        self.assertEqual(cam.reenter, 0)
        self.assertEqual(cam.overlap, 0)
        self.assertEqual(cam.after_release, 0)
        self.assertEqual(cam.release_calls, 1)
        self.assertGreater(cam.grab_calls, 10)

        # --- Part 2: keyframes lock closure (AST check + Audit deque + concurrent read/clear stress) ---
        mgr_src = open(os.path.join(REPO_ROOT, "plugin", "sidecar", "companion", "manager.py"), encoding="utf-8").read()
        tree = ast.parse(mgr_src)
        bare_lines = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr == "keyframes"
            and isinstance(node.value, ast.Attribute) and node.value.attr == "sensor"
        ]
        self.assertEqual(bare_lines, [], f"manager.py still accesses sensor.keyframes directly at lines: {bare_lines}")

        # 2a) Concurrent readers + clear_keyframes + push_keyframe
        s_kf = VisionSensor(frames_dir=self.frames_dir)
        kf_stop = threading.Event()
        kf_errs: list[Exception] = []
        sample_img = Image.new("RGB", (64, 36), (120, 140, 160))

        def _kf_writer():
            try:
                for i in range(200):
                    s_kf.push_keyframe(sample_img, label=f"t{i}")
                    if i % 3 == 0:
                        s_kf.clear_keyframes()
            except Exception as exc:
                kf_errs.append(exc)
            finally:
                kf_stop.set()

        def _kf_reader():
            try:
                while not kf_stop.is_set():
                    _ = s_kf.keyframe_count()
                    latest = s_kf.latest_keyframe()
                    if latest is not None:
                        _, im = latest
                        self.assertEqual(im.size, (64, 36))
                    snap = s_kf.snapshot_keyframes()
                    if snap:
                        self.assertGreater(len(snap), 0)
            except Exception as exc:
                kf_errs.append(exc)

        r_ths = [threading.Thread(target=_kf_reader) for _ in range(4)]
        w_th = threading.Thread(target=_kf_writer)
        for t in r_ths:
            t.start()
        w_th.start()
        w_th.join(timeout=5.0)
        for t in r_ths:
            t.join(timeout=5.0)
        self.assertEqual(kf_errs, [])

        # 2b) Audit deque on capture_contact_sheet_now
        class _AuditSvc:
            def __init__(self, fdir):
                self.frames_dir = fdir
                self.data_dir = os.path.dirname(fdir)
            def save_frame(self, img, tag="game"):
                return ""
            def maybe_prune_frames(self):
                return None

        mgr_audit = CompanionManager(_AuditSvc(self.frames_dir), dry_run=True)
        unlocked: list[str] = []
        sensor_a = mgr_audit.sensor

        class _AuditDeque(deque):
            def _chk(self, op):
                if not sensor_a._state_lock.locked():
                    unlocked.append(op)
            def __len__(self): self._chk("len"); return super().__len__()
            def __bool__(self): self._chk("bool"); return super().__len__() > 0
            def __getitem__(self, i): self._chk("getitem"); return super().__getitem__(i)
            def __iter__(self): self._chk("iter"); return super().__iter__()

        sensor_a.keyframes = _AuditDeque(maxlen=4)
        mgr_audit._grab_current_image = lambda allow_fallback_on_none=False: Image.new("RGB", (64, 36), (255, 255, 255))
        cs_res = mgr_audit.capture_contact_sheet_now({})
        mgr_audit.close()
        self.assertTrue(cs_res.get("ok"))
        self.assertEqual(unlocked, [], f"Unlocked keyframes accesses: {unlocked}")

        # --- Part 3 & 4: up_fn transient/persistent recovery + emergency_stop path ---
        class _RecoverFakeU32:
            def __init__(self):
                self.lock = threading.Lock()
                self.events: list[tuple[str, int]] = []
                self.fail_mouse_up_times = 0
                self.fail_vk_up_times: dict[int, int] = {}

            def SetCursorPos(self, x, y):
                with self.lock:
                    self.events.append(("move", (int(x), int(y))))
                return 1

            def mouse_event(self, flags, dx, dy, data, extra):
                fl = int(flags)
                if fl in (0x0004, 0x0010) and self.fail_mouse_up_times > 0:
                    self.fail_mouse_up_times -= 1
                    raise OSError("simulated mouse up failure")
                with self.lock:
                    self.events.append(("mouse", fl))
                return 1

            def SendInput(self, n, ptr, size):
                inp = _ctypes.cast(ptr, _ctypes.POINTER(omnivisiond._INPUT)).contents
                ki = inp.union.ki
                is_up = bool(int(ki.dwFlags) & omnivisiond.KEYEVENTF_KEYUP)
                vk = int(ki.wVk) or int(ki.wScan)
                if is_up and self.fail_vk_up_times.get(vk, 0) > 0:
                    self.fail_vk_up_times[vk] -= 1
                    raise OSError(f"simulated key up failure {vk}")
                with self.lock:
                    self.events.append(("key_up" if is_up else "key_down", vk))
                return 1

        fu = _RecoverFakeU32()
        orig_has_w = hasattr(_ctypes, "windll")
        orig_w = getattr(_ctypes, "windll", None)
        orig_sleep = omnivisiond.time.sleep
        orig_grab = omnivisiond.grab
        orig_vs = omnivisiond.virtual_screen
        orig_lw = omnivisiond.list_windows
        orig_dr = omnivisiond.DATA_ROOT
        try:
            _ctypes.windll = _types.SimpleNamespace(user32=fu)
            omnivisiond.DATA_ROOT = self.tmp.name
            omnivisiond.time.sleep = lambda s: orig_sleep(min(float(s), 0.002))
            omnivisiond.virtual_screen = lambda: (0, 0, 1280, 720)
            omnivisiond.list_windows = lambda: []

            # 3a) Transient LEFTUP failure once -> immediate retry succeeds
            drv = SafeGameDriver(dry_run=True)
            fu.fail_mouse_up_times = 1
            omnivisiond.click_at(10, 20, "left", False, driver=drv)
            self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0002), 1)
            self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0004), 1)
            self.assertEqual(len(drv._ext_holds), 0)
            self.assertFalse(drv.emergency_stop_event.is_set())

            # 3b) Transient shift KEYUP failure once -> immediate retry succeeds
            fu.events.clear()
            fu.fail_vk_up_times[omnivisiond.VK["shift"]] = 1
            omnivisiond.send_keys("shift+a", driver=drv)
            shift_vk = omnivisiond.VK["shift"]
            self.assertEqual(sum(1 for k, v in fu.events if k == "key_down" and v == shift_vk), 1)
            self.assertEqual(sum(1 for k, v in fu.events if k == "key_up" and v == shift_vk), 1)
            self.assertEqual(len(drv._ext_holds), 0)

            # 3c) Persistent LEFTUP failure (fails both initial + retry) -> estop triggered & hold kept for release_all
            fu.events.clear()
            fu.fail_mouse_up_times = 99
            omnivisiond.click_at(10, 20, "left", False, driver=drv)
            self.assertTrue(drv.emergency_stop_event.is_set(), "Persistent LEFTUP failure must trigger estop")
            self.assertEqual(len(drv._ext_holds), 1, "Persistent LEFTUP failure must preserve hold registration")
            fu.fail_mouse_up_times = 0
            drv.release_all()
            self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0004), 1)
            self.assertEqual(len(drv._ext_holds), 0)
            drv.close()

            # 4) Emergency-stop path: concurrent estop during click hold + post-estop zero downs & zero cursor moves
            class _Args:
                port = 0
                data_dir = self.tmp.name
                frames_dir = self.frames_dir
                max_wh_ratio = 25.0
                cache_size = 8
                no_ocr = True
                profile = "standard"
                allow_cloud = False
                auth_token = "v1712_estop_tok_0123456789abcdef"

            svc = omnivisiond.Service(_Args())
            try:
                fu.events.clear()
                in_grab = threading.Event()
                go_grab = threading.Event()
                gc = [0]
                def _estop_grab(region=None):
                    gc[0] += 1
                    if gc[0] == 3:
                        in_grab.set()
                        go_grab.wait(timeout=2.0)
                    return Image.new("RGB", (1280, 720), (30, 30, 30))

                omnivisiond.grab = _estop_grab
                t_act = threading.Thread(
                    target=lambda: svc.act({"action": "click", "x": 80, "y": 90, "verify": "auto", "waitMs": 0})
                )
                t_act.start()
                self.assertTrue(in_grab.wait(timeout=2.0))
                self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0002), 1)
                self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0004), 0)
                # Trigger emergency stop while left button is held
                svc.companion.driver.trigger_emergency_stop("TEST_V1712_ESTOP")
                self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0004), 1)
                go_grab.set()
                t_act.join(timeout=2.0)
                self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0002), 1)
                self.assertEqual(sum(1 for k, v in fu.events if k == "mouse" and v == 0x0004), 1)

                # After emergency stop, zero new downs AND zero SetCursorPos moves
                fu.events.clear()
                with self.assertRaises(RuntimeError):
                    omnivisiond.click_at(50, 60, "left", False, driver=svc.companion.driver)
                with self.assertRaises(RuntimeError):
                    omnivisiond.send_keys("ctrl+s", driver=svc.companion.driver)
                with self.assertRaises(RuntimeError):
                    omnivisiond.send_unicode("hi", driver=svc.companion.driver)
                r_post = svc.act({"action": "click", "x": 50, "y": 60, "verify": "none", "waitMs": 0})
                self.assertFalse(r_post["ok"])
                self.assertEqual(fu.events, [], f"Post-estop emitted unexpected events: {fu.events}")
            finally:
                svc.companion.close()
        finally:
            omnivisiond.time.sleep = orig_sleep
            omnivisiond.grab = orig_grab
            omnivisiond.DATA_ROOT = orig_dr
            omnivisiond.virtual_screen = orig_vs
            omnivisiond.list_windows = orig_lw
            if orig_has_w:
                _ctypes.windll = orig_w
            elif hasattr(_ctypes, "windll"):
                delattr(_ctypes, "windll")

        print(
            f"[v0.17.12 regress_t32] singleton_grabs={cam.grab_calls} reenter={cam.reenter} "
            f"overlap={cam.overlap} after_release={cam.after_release} release_calls={cam.release_calls} "
            f"bare_kf=0 unlocked_kf=0 up_retry=ok persistent_estop_recovery=ok estop_post_events=0",
            flush=True,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
