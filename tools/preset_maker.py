#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OmniVision Companion v0.17.0 — Visual ROI & Template Preset Maker (`tools/preset_maker.py`).

Lets players drag-select an HP bar or icon on a game screenshot to auto-sample RGB ranges
or crop a template PNG, and export a ready-to-use `presets/games/<name>.json` file.

GUI mode (Windows/macOS/Linux with Tkinter):
    python tools/preset_maker.py --image path/to/screenshot.png --out presets/games/my_game.json

Headless / Scriptable CLI mode (also used in CI tests):
    python tools/preset_maker.py --headless --image shot.png --roi 50,430,220,20 \
        --rule-type color_ratio --key q --name my_game --out presets/games/my_game.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import numpy as np
from PIL import Image


def sample_roi_color_range(
    img: Image.Image,
    pixel_rect: tuple[int, int, int, int],
    margin: int = 25,
) -> dict[str, Any]:
    """Compute normalized [rx, ry, rw, rh] and 10th-90th percentile RGB bounds with margin."""
    w, h = img.size
    x, y, rw, rh = [int(v) for v in pixel_rect]
    x = max(0, min(w - 1, x))
    y = max(0, min(h - 1, y))
    rw = max(2, min(w - x, rw))
    rh = max(2, min(h - y, rh))

    crop = img.convert("RGB").crop((x, y, x + rw, y + rh))
    arr = np.asarray(crop, dtype=np.uint8).reshape(-1, 3)
    lo = np.percentile(arr, 10, axis=0)
    hi = np.percentile(arr, 90, axis=0)
    rgb_min = [max(0, int(lo[c] - margin)) for c in range(3)]
    rgb_max = [min(255, int(hi[c] + margin)) for c in range(3)]

    return {
        "roi": [round(x / w, 4), round(y / h, 4), round(rw / w, 4), round(rh / h, 4)],
        "rgbMin": rgb_min,
        "rgbMax": rgb_max,
        "pixelRect": [x, y, rw, rh],
        "cropImage": crop,
    }


def build_preset_json(
    preset_name: str,
    rule_id: str,
    rule_type: str,
    sampled: dict[str, Any],
    key: str = "q",
    gamepad_button: str = "",
    operator: str = "lt",
    threshold: float = 0.30,
    cooldown_ms: int = 3000,
    template_rel_path: str = "",
    genre: str = "action_rpg",
) -> dict[str, Any]:
    """Build a standard FastReflexEngine v0.17.0 preset JSON document."""
    action: dict[str, Any]
    if gamepad_button:
        action = {"type": "gamepad_button", "button": gamepad_button.lower(), "durationMs": 80}
    else:
        action = {"type": "tap", "key": key.lower(), "durationMs": 60}

    if rule_type == "template_match":
        cond: dict[str, Any] = {
            "type": "template_match",
            "roi": sampled["roi"],
            "template": template_rel_path,
            "threshold": float(threshold if threshold > 0.5 else 0.80),
        }
    else:
        cond = {
            "type": "color_ratio",
            "roi": sampled["roi"],
            "rgbMin": sampled["rgbMin"],
            "rgbMax": sampled["rgbMax"],
            "operator": operator,
            "threshold": float(threshold),
        }

    return {
        "name": preset_name,
        "genre": genre,
        "description": f"由 tools/preset_maker.py 自动采样的快反射预设（{rule_type}）",
        "fps": 20,
        "rules": [
            {
                "id": rule_id,
                "name": rule_id,
                "modes": ["normal", "dodge_priority"],
                "condition": cond,
                "cooldownMs": int(cooldown_ms),
                "action": action,
            }
        ],
    }


def export_preset_headless(
    image_path: str,
    pixel_rect: tuple[int, int, int, int],
    out_json: str,
    preset_name: str = "custom_game",
    rule_id: str = "auto_rule_1",
    rule_type: str = "color_ratio",
    key: str = "q",
    gamepad_button: str = "",
    operator: str = "lt",
    threshold: float = 0.30,
    cooldown_ms: int = 3000,
    margin: int = 25,
) -> dict[str, Any]:
    with Image.open(image_path) as img:
        sampled = sample_roi_color_range(img, pixel_rect, margin=margin)
        out_dir = os.path.dirname(os.path.abspath(out_json))
        os.makedirs(out_dir, exist_ok=True)
        tpl_rel = ""
        if rule_type == "template_match":
            tpl_dir = os.path.join(out_dir, "templates")
            os.makedirs(tpl_dir, exist_ok=True)
            tpl_fn = f"{rule_id}.png"
            tpl_abs = os.path.join(tpl_dir, tpl_fn)
            sampled["cropImage"].save(tpl_abs)
            tpl_rel = f"templates/{tpl_fn}"

        doc = build_preset_json(
            preset_name=preset_name,
            rule_id=rule_id,
            rule_type=rule_type,
            sampled=sampled,
            key=key,
            gamepad_button=gamepad_button,
            operator=operator,
            threshold=threshold,
            cooldown_ms=cooldown_ms,
            template_rel_path=tpl_rel,
        )
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    return {"ok": True, "out": out_json, "template": tpl_rel, "preset": doc}


def launch_gui(args: argparse.Namespace) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox
    from PIL import ImageTk

    root = tk.Tk()
    root.title("OmniVision v0.17 Preset Maker — 可视化 ROI 取色与模板裁剪")

    img_path = args.image
    if not img_path:
        img_path = filedialog.askopenfilename(
            title="选择一张游戏截图 (PNG / JPG)",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp")],
        )
    if not img_path or not os.path.isfile(img_path):
        messagebox.showinfo("提示", "未选择截图，已退出。")
        return

    orig_img = Image.open(img_path).convert("RGB")
    max_w, max_h = 1100, 680
    scale = min(1.0, max_w / orig_img.width, max_h / orig_img.height)
    disp_img = orig_img.resize((int(orig_img.width * scale), int(orig_img.height * scale)))
    tk_img = ImageTk.PhotoImage(disp_img)

    ctrl = tk.Frame(root, padx=8, pady=6)
    ctrl.pack(fill="x")
    tk.Label(ctrl, text="规则类型:").pack(side="left")
    rtype_var = tk.StringVar(value=args.rule_type)
    tk.OptionMenu(ctrl, rtype_var, "color_ratio", "template_match").pack(side="left", padx=4)
    tk.Label(ctrl, text="触发按键:").pack(side="left")
    key_var = tk.StringVar(value=args.key)
    tk.Entry(ctrl, textvariable=key_var, width=8).pack(side="left", padx=4)
    tk.Label(ctrl, text="手柄键(可选):").pack(side="left")
    pad_var = tk.StringVar(value=args.gamepad_button)
    tk.Entry(ctrl, textvariable=pad_var, width=8).pack(side="left", padx=4)
    status_var = tk.StringVar(value="在截图上拖拽左键框选目标区域（血条或提示图标）")
    tk.Label(ctrl, textvariable=status_var, fg="#2060c0").pack(side="left", padx=12)

    canvas = tk.Canvas(root, width=disp_img.width, height=disp_img.height, cursor="cross")
    canvas.pack()
    canvas.create_image(0, 0, anchor="nw", image=tk_img)

    sel = {"x0": 0, "y0": 0, "rect_id": None, "pixel_rect": None}

    def on_down(ev):
        sel["x0"], sel["y0"] = ev.x, ev.y
        if sel["rect_id"]:
            canvas.delete(sel["rect_id"])
        sel["rect_id"] = canvas.create_rectangle(ev.x, ev.y, ev.x, ev.y, outline="#ff3b30", width=2)

    def on_drag(ev):
        if sel["rect_id"]:
            canvas.coords(sel["rect_id"], sel["x0"], sel["y0"], ev.x, ev.y)

    def on_up(ev):
        x0, x1 = sorted([sel["x0"], ev.x])
        y0, y1 = sorted([sel["y0"], ev.y])
        px = int(x0 / scale)
        py = int(y0 / scale)
        pw = max(4, int((x1 - x0) / scale))
        ph = max(4, int((y1 - y0) / scale))
        sel["pixel_rect"] = (px, py, pw, ph)
        info = sample_roi_color_range(orig_img, sel["pixel_rect"])
        status_var.set(f"已选 ROI={info['roi']} | RGB={info['rgbMin']}..{info['rgbMax']}")

    def on_save():
        if not sel["pixel_rect"]:
            messagebox.showwarning("提示", "请先在截图上拖拽框选区域。")
            return
        out = args.out or filedialog.asksaveasfilename(
            title="导出预设 JSON",
            defaultextension=".json",
            initialfile="my_game_preset.json",
            filetypes=[("JSON", "*.json")],
        )
        if not out:
            return
        res = export_preset_headless(
            image_path=img_path,
            pixel_rect=sel["pixel_rect"],
            out_json=out,
            preset_name=args.name or os.path.splitext(os.path.basename(out))[0],
            rule_id=args.rule_id,
            rule_type=rtype_var.get(),
            key=key_var.get(),
            gamepad_button=pad_var.get().strip(),
            operator=args.operator,
            threshold=args.threshold,
            cooldown_ms=args.cooldown_ms,
        )
        messagebox.showinfo("导出成功", f"已导出预设：\n{res['out']}")

    tk.Button(ctrl, text="导出预设 JSON", command=on_save, bg="#2f6feb", fg="white").pack(side="right")
    canvas.bind("<ButtonPress-1>", on_down)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_up)
    root.mainloop()


def main() -> None:
    ap = argparse.ArgumentParser(description="OmniVision v0.17 Visual ROI & Template Preset Maker")
    ap.add_argument("--image", default="", help="Input game screenshot path")
    ap.add_argument("--out", default="", help="Output preset JSON path")
    ap.add_argument("--headless", action="store_true", help="Run without GUI (requires --image, --roi, --out)")
    ap.add_argument("--roi", default="", help="Pixel rect x,y,w,h for headless mode")
    ap.add_argument("--name", default="custom_game", help="Preset display name")
    ap.add_argument("--rule-id", default="auto_rule_1", help="Rule ID")
    ap.add_argument("--rule-type", default="color_ratio", choices=["color_ratio", "template_match"])
    ap.add_argument("--key", default="q", help="Keyboard key to tap")
    ap.add_argument("--gamepad-button", default="", help="Optional Xbox gamepad button (a/b/x/y/lb/rb/etc.)")
    ap.add_argument("--operator", default="lt", choices=["lt", "lte", "gt", "gte"])
    ap.add_argument("--threshold", type=float, default=0.30)
    ap.add_argument("--cooldown-ms", type=int, default=3000)
    ap.add_argument("--margin", type=int, default=25)
    args = ap.parse_args()

    if args.headless:
        if not args.image or not args.roi or not args.out:
            raise SystemExit("--headless requires --image, --roi x,y,w,h, and --out")
        parts = [int(float(p.strip())) for p in args.roi.split(",")]
        if len(parts) != 4:
            raise SystemExit("--roi must be 4 numbers: x,y,w,h")
        res = export_preset_headless(
            image_path=args.image,
            pixel_rect=(parts[0], parts[1], parts[2], parts[3]),
            out_json=args.out,
            preset_name=args.name,
            rule_id=args.rule_id,
            rule_type=args.rule_type,
            key=args.key,
            gamepad_button=args.gamepad_button,
            operator=args.operator,
            threshold=args.threshold,
            cooldown_ms=args.cooldown_ms,
            margin=args.margin,
        )
        print(json.dumps({"ok": True, "out": res["out"], "template": res["template"]}, ensure_ascii=False))
    else:
        launch_gui(args)


if __name__ == "__main__":
    main()
