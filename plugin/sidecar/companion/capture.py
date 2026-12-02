# -*- coding: utf-8 -*-
"""DXGI screen capture (with PIL ImageGrab fallback), low-cost 64x40 frame-diff gating,
and 2x2 timestamped Contact Sheet builder for DeepSeek-V4.1-Flash native vision."""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Callable

import numpy as np
from PIL import Image, ImageDraw

try:
    import dxcam  # type: ignore
except Exception:
    dxcam = None

try:
    from PIL import ImageGrab
except Exception:
    ImageGrab = None

# Module-level lock & singleton refcount table:
# dxcam.create() can return a process-wide singleton camera object; serializing all
# create/grab/release calls at module level prevents cross-instance re-entry or early release.
_CAMERA_LOCK = threading.Lock()
_CAMERA_REFCOUNTS: dict[int, int] = {}


class VisionSensor:
    """Captures window/screen frames with minimal CPU overhead and builds 2x2 contact sheets."""

    def __init__(self, frames_dir: str, max_keyframes: int = 4, on_frame_saved: Callable[[], None] | None = None):
        self.frames_dir = frames_dir
        os.makedirs(self.frames_dir, exist_ok=True)
        self.max_keyframes = max(1, min(4, int(max_keyframes)))
        self._camera_lock = _CAMERA_LOCK
        self._state_lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._camera = None
        self._camera_ref_id: int | None = None
        self.backend = "pil"
        self.last_thumb: np.ndarray | None = None
        self.keyframes: deque[tuple[str, Image.Image]] = deque(maxlen=self.max_keyframes)
        self.total_grabs = 0
        self.static_skips = 0
        self.last_diff = 0.0
        self.last_block_diff = 0.0
        self.on_frame_saved = on_frame_saved
        self._init_camera()

    def _init_camera(self) -> None:
        with _CAMERA_LOCK:
            if self._closing or self._closed:
                self.backend = "pil"
                return
            if dxcam is not None and os.name == "nt":
                try:
                    cam = dxcam.create(output_color="RGB")
                    if cam is not None:
                        self._camera = cam
                        cid = id(cam)
                        self._camera_ref_id = cid
                        _CAMERA_REFCOUNTS[cid] = _CAMERA_REFCOUNTS.get(cid, 0) + 1
                        self.backend = "dxcam"
                        return
                except Exception:
                    self._camera = None
                    self._camera_ref_id = None
            self.backend = "pil"

    def mark_closing(self) -> None:
        """Non-blocking freeze flag so new grab_region calls stop immediately during shutdown Phase 1."""
        self._closing = True

    def close(self) -> None:
        """Idempotently detach and (only for the last active holder of a shared DXcam singleton)
        release the underlying camera handle under the module-level _CAMERA_LOCK.
        Uses defensive duck-typing instead of assuming stop()/release()/close() exist."""
        self._closing = True
        with _CAMERA_LOCK:
            if self._closed:
                return
            self._closed = True
            cam = self._camera
            self._camera = None
            ref_id = self._camera_ref_id
            self._camera_ref_id = None
            if cam is not None:
                cid = id(cam)
                if ref_id == cid and cid in _CAMERA_REFCOUNTS:
                    rem = _CAMERA_REFCOUNTS[cid] - 1
                    if rem <= 0:
                        _CAMERA_REFCOUNTS.pop(cid, None)
                        should_release = True
                    else:
                        _CAMERA_REFCOUNTS[cid] = rem
                        should_release = False
                else:
                    should_release = _CAMERA_REFCOUNTS.get(cid, 0) <= 0
                if should_release:
                    try:
                        if getattr(cam, "is_capturing", False):
                            stop_fn = getattr(cam, "stop", None)
                            if callable(stop_fn):
                                stop_fn()
                    except Exception:
                        pass
                    try:
                        release_fn = getattr(cam, "release", None)
                        if callable(release_fn):
                            release_fn()
                        else:
                            close_fn = getattr(cam, "close", None)
                            if callable(close_fn):
                                close_fn()
                    except Exception:
                        pass
                del cam
        with self._state_lock:
            self.keyframes.clear()
            self.last_thumb = None

    def grab_region(
        self,
        region: tuple[int, int, int, int] | None = None,
        fallback_grab: Callable[[tuple[int, int, int, int] | None], Image.Image] | None = None,
        allow_fallback_on_none: bool = False,
    ) -> Image.Image | None:
        """Grab (x, y, w, h) as RGB PIL.Image.
        When allow_fallback_on_none=False (background polling), DXGI returning None means
        the compositor presented no new frame -> returns None to save CPU.
        When allow_fallback_on_none=True (on-demand ocr_crop / snap), falls back to PIL/GDI
        so static screens always yield a valid image."""
        if self._closing or self._closed:
            return None
        with self._state_lock:
            self.total_grabs += 1
        use_fallback = False
        with _CAMERA_LOCK:
            if self._closing or self._closed:
                return None
            cam = self._camera
            if cam is not None:
                try:
                    dx_region = None
                    if region is not None:
                        x, y, w, h = region
                        x1 = max(0, int(x))
                        y1 = max(0, int(y))
                        x2 = int(x) + int(w)
                        y2 = int(y) + int(h)
                        if x2 <= x1 or y2 <= y1:
                            raise ValueError("Invalid clamped DXGI region")
                        dx_region = (x1, y1, x2, y2)
                    frame = cam.grab(region=dx_region)
                    if frame is not None:
                        # Copy frame payload inside _CAMERA_LOCK before releasing lock so
                        # DXGI buffer ownership cannot race with concurrent grab/close.
                        if isinstance(frame, Image.Image):
                            return frame.copy()
                        return Image.fromarray(np.array(frame, copy=True))
                    if not allow_fallback_on_none:
                        return None
                    use_fallback = True
                except Exception:
                    use_fallback = True
            else:
                use_fallback = True
        if not use_fallback or self._closing or self._closed:
            return None
        if fallback_grab is not None:
            return fallback_grab(region)
        if ImageGrab is not None:
            bbox = None
            if region is not None:
                x, y, w, h = region
                bbox = (int(x), int(y), int(x + w), int(y + h))
            return ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")
        return None

    @staticmethod
    def _to_thumb_gray(img: Image.Image) -> np.ndarray:
        small = img.convert("L").resize((64, 40), Image.Resampling.BILINEAR)
        return np.asarray(small, dtype=np.int16)

    def frame_diff_score(self, img: Image.Image) -> float:
        """Compute mean absolute pixel difference (0..255) on 64x40 grayscale thumbnail."""
        thumb = self._to_thumb_gray(img)
        with self._state_lock:
            if self.last_thumb is None:
                self.last_thumb = thumb
                return 255.0
            return float(np.mean(np.abs(thumb - self.last_thumb)))

    def reset_baseline(self) -> None:
        with self._state_lock:
            self.last_thumb = None

    def is_scene_changed(
        self,
        img: Image.Image,
        threshold: float = 4.5,
        block_threshold: float | None = None,
    ) -> tuple[bool, float]:
        thumb = self._to_thumb_gray(img)
        with self._state_lock:
            if self.last_thumb is None:
                self.last_thumb = thumb
                self.last_diff = 255.0
                self.last_block_diff = 255.0
                return True, 255.0
            abs_diff = np.abs(thumb - self.last_thumb)
            diff = float(np.mean(abs_diff))
            # Also evaluate 8x5 localized blocks (8x8 px each on 64x40 thumb) so small-area changes
            # (subtitles, typing in Notepad, UI popups) are not washed out by full-window averaging.
            max_block = float(abs_diff.reshape(5, 8, 8, 8).mean(axis=(1, 3)).max())
            self.last_diff = round(diff, 3)
            self.last_block_diff = round(max_block, 3)
            blk_thr = max(float(threshold) * 4.0, 18.0) if block_threshold is None else float(block_threshold)
            if diff >= threshold or max_block >= blk_thr:
                self.last_thumb = thumb
                return True, round(max(diff, max_block if diff < threshold else diff), 3)
            self.static_skips += 1
            return False, round(diff, 3)

    def push_keyframe(self, img: Image.Image, label: str | None = None) -> None:
        ts = label or time.strftime("%H:%M:%S")
        copied = img.copy()
        with self._state_lock:
            self.keyframes.append((ts, copied))

    def clear_keyframes(self) -> None:
        with self._state_lock:
            self.keyframes.clear()

    def keyframe_count(self) -> int:
        with self._state_lock:
            return len(self.keyframes)

    def latest_keyframe(self) -> tuple[str, Image.Image] | None:
        """Atomically check non-empty and return the latest (ts, img) pair under _state_lock."""
        with self._state_lock:
            if not self.keyframes:
                return None
            return self.keyframes[-1]

    def snapshot_keyframes(self) -> list[tuple[str, Image.Image]]:
        """Return a thread-safe shallow copy of buffered keyframes under _state_lock."""
        with self._state_lock:
            return list(self.keyframes)

    @staticmethod
    def build_contact_sheet(
        frames: list[tuple[str, Image.Image]],
        cell_size: tuple[int, int] = (640, 360),
    ) -> Image.Image:
        """Pack 1..4 timestamped frames into a single 2x2 (1280x720) contact sheet."""
        if not frames:
            raise ValueError("frames must not be empty")
        w, h = cell_size
        canvas = Image.new("RGB", (w * 2, h * 2), (16, 18, 22))
        draw = ImageDraw.Draw(canvas)
        positions = [(0, 0), (w, 0), (0, h), (w, h)]
        selected = frames[-4:]
        for idx, (ts, img) in enumerate(selected):
            resized = img.convert("RGB").resize((w, h), Image.Resampling.BILINEAR)
            px, py = positions[idx]
            canvas.paste(resized, (px, py))
            tag = f"#{idx + 1} {ts}"
            box_w = min(w - 16, max(108, len(tag) * 9 + 16))
            draw.rectangle([px + 8, py + 8, px + 8 + box_w, py + 32], fill=(0, 0, 0))
            draw.text((px + 14, py + 12), tag, fill=(255, 232, 92))
        return canvas

    def save_contact_sheet(
        self,
        frames: list[tuple[str, Image.Image]] | None = None,
        cell_size: tuple[int, int] = (640, 360),
        quality: int = 84,
    ) -> str:
        use_frames = frames if frames is not None else self.snapshot_keyframes()
        sheet = self.build_contact_sheet(use_frames, cell_size=cell_size)
        fname = f"sheet_{int(time.time() * 1000)}.jpg"
        out_path = os.path.join(self.frames_dir, fname)
        sheet.save(out_path, format="JPEG", quality=quality, optimize=True)
        if callable(self.on_frame_saved):
            try:
                self.on_frame_saved()
            except Exception:
                pass
        return out_path

    def status(self) -> dict:
        with self._state_lock:
            return {
                "backend": self.backend,
                "dxcamAvailable": dxcam is not None,
                "closing": self._closing,
                "closed": self._closed,
                "bufferedKeyframes": len(self.keyframes),
                "totalGrabs": self.total_grabs,
                "staticSkips": self.static_skips,
                "lastDiff": self.last_diff,
                "lastBlockDiff": self.last_block_diff,
            }
