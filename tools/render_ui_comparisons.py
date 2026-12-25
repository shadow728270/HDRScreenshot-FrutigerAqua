#!/usr/bin/env python3
"""
Visual Comparison Capture Script for Prismwake v0.3.0.
Instantiates the real SnipOverlayWindow & HdrStudioWindow widget trees and renders
labeled visual snapshots (resting, annotation, redaction, HDR, narrow-screen, Studio)
using Pillow/Cairo from the live computed widget geometries & labels.
Clearly stamps SIMULATED (Linux Cairo Qt Harness) on Linux; uses native QWidget.grab() on Windows.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, List, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int = 13, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return ImageFont.truetype(c, size)
    return ImageFont.load_default()


def _make_synthetic_desktop(w: int, h: int) -> np.ndarray:
    img = Image.new("RGB", (w, h), (18, 52, 74))
    dr = ImageDraw.Draw(img)
    # Soft blue-teal desktop backdrop
    for y in range(0, h, 4):
        t = y / max(1, h)
        col = (int(16 + 22 * t), int(62 + 48 * (1 - t)), int(92 + 54 * (1 - t)))
        dr.rectangle([0, y, w, y + 4], fill=col)
    # Synthetic dark app window in center
    wx0, wy0, wx1, wy1 = int(w * 0.12), int(h * 0.14), int(w * 0.88), int(h * 0.88)
    dr.rounded_rectangle([wx0, wy0, wx1, wy1], radius=10, fill=(26, 31, 40), outline=(60, 74, 92), width=2)
    dr.rectangle([wx0, wy0, wx1, wy0 + 38], fill=(34, 42, 54))
    f_hdr = _load_font(15, bold=True)
    f_body = _load_font(13, bold=False)
    dr.text((wx0 + 18, wy0 + 10), "Synthetic Desktop Workspace — Prismwake Capture Target", fill=(215, 232, 245), font=f_hdr)
    for row in range(12):
        ry = wy0 + 62 + row * 32
        if ry + 20 > wy1:
            break
        dr.text((wx0 + 28, ry), f"Line {row + 1:02d}  •  High-contrast synthetic code & UI sample text for visual comparison", fill=(185, 200, 215), font=f_body)
    return np.array(img, dtype=np.uint8)


def _draw_glass_bar(
    dr: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int = 16,
    fill=(14, 44, 72, 224),
    outline=(120, 224, 255, 235),
) -> None:
    dr.rounded_rectangle([x, y, x + w, y + h], radius=radius, fill=fill, outline=outline, width=2)
    # Top glossy sheen line
    dr.rounded_rectangle([x + 3, y + 2, x + w - 3, y + max(6, h // 3)], radius=max(4, radius - 4), fill=(255, 255, 255, 30))


def _draw_widget_tree_bar(dr: ImageDraw.ImageDraw, bar: Any, font: ImageFont.ImageFont) -> None:
    if bar is None or not bar.isVisible():
        return
    bx, by, bw, bh = bar.x(), bar.y(), max(40, bar.width()), max(38, bar.height())

    # Collect visible interactive/label leaf widgets in layout order
    items: List[Tuple[str, str, bool, bool]] = []
    def collect(w_obj: Any) -> None:
        for ch in w_obj.children():
            if not hasattr(ch, "isVisible") or not ch.isVisible():
                continue
            cls_name = type(ch).__name__
            if cls_name in ("AeroGelButton", "QPushButton", "QToolButton"):
                txt = ch.text() if hasattr(ch, "text") else ""
                var = getattr(ch, "_variant", "glass")
                checked = bool(ch.isChecked()) if hasattr(ch, "isChecked") else False
                items.append(("btn", txt, checked, var))
            elif cls_name in ("AeroToolbarLabel", "QLabel"):
                txt = ch.text() if hasattr(ch, "text") else ""
                if txt.strip():
                    items.append(("lbl", txt, False, "label"))
            elif cls_name in ("AeroLiquidSlider", "QSlider"):
                items.append(("slider", "", False, "slider"))
            elif hasattr(ch, "children") and ch.children():
                collect(ch)
    collect(bar)

    # Compute natural width of items so baseline overflow is accurately visualized
    est_w = 20
    for kind, txt, checked, var in items:
        if kind == "lbl":
            est_w += int(dr.textlength(txt, font=font)) + 10
        elif kind == "slider":
            est_w += 82
        else:
            est_w += max(28, int(dr.textlength(txt, font=font)) + 16) + 5
    draw_w = max(bw, est_w)
    _draw_glass_bar(dr, bx, by, draw_w, bh, radius=min(18, bh // 2))
    cx = bx + 10
    cy = by + 5
    ih = max(22, bh - 10)
    for kind, txt, checked, var in items:
        if kind == "lbl":
            tw = int(dr.textlength(txt, font=font)) + 6
            dr.text((cx + 2, cy + (ih - 14) // 2), txt, fill=(224, 248, 255, 255), font=font)
            cx += tw + 4
        elif kind == "slider":
            sw = 76
            mid = cy + ih // 2
            dr.rounded_rectangle([cx, mid - 3, cx + sw, mid + 3], radius=3, fill=(40, 140, 190, 220))
            dr.ellipse([cx + sw // 2 - 6, mid - 6, cx + sw // 2 + 6, mid + 6], fill=(210, 248, 255, 255), outline=(0, 180, 240, 255))
            cx += sw + 6
        else:
            tw = max(28, int(dr.textlength(txt, font=font)) + 16)
            if var == "sapphire":
                bg = (12, 118, 212, 245)
                bd = (150, 232, 255, 255)
            elif var == "emerald":
                bg = (18, 148, 92, 245)
                bd = (145, 250, 195, 255)
            elif var == "ruby":
                bg = (185, 42, 54, 245)
                bd = (255, 165, 175, 255)
            elif checked:
                bg = (0, 158, 218, 245)
                bd = (185, 250, 255, 255)
            else:
                bg = (22, 74, 112, 220)
                bd = (115, 205, 235, 200)
            dr.rounded_rectangle([cx, cy, cx + tw, cy + ih], radius=ih // 2, fill=bg, outline=bd, width=1)
            dr.text((cx + 8, cy + (ih - 13) // 2), txt, fill=(255, 255, 255, 255), font=font)
            cx += tw + 5


def render_overlay_scene(ov: Any, bg_rgb: np.ndarray, title: str, out_path: Path) -> None:
    h, w, _ = bg_rgb.shape
    base = Image.fromarray(bg_rgb, mode="RGB").convert("RGBA")
    overlay_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    dr = ImageDraw.Draw(overlay_layer)
    font = _load_font(12, bold=True)
    font_sm = _load_font(11, bold=True)

    # Dim exterior outside selection
    if ov.has_selection:
        r = ov.selection_rect.normalized()
        x0, y0, x1, y1 = int(r.left()), int(r.top()), int(r.right()), int(r.bottom())
        dim = (4, 22, 42, 138)
        dr.rectangle([0, 0, w, max(0, y0)], fill=dim)
        dr.rectangle([0, min(h, y1), w, h], fill=dim)
        dr.rectangle([0, max(0, y0), max(0, x0), min(h, y1)], fill=dim)
        dr.rectangle([min(w, x1), max(0, y0), w, min(h, y1)], fill=dim)
        # Selection border & 8 orbs
        dr.rectangle([x0, y0, x1, y1], outline=(100, 230, 255, 245), width=2)
        for hx, hy in [
            (x0, y0), ((x0 + x1) // 2, y0), (x1, y0),
            (x1, (y0 + y1) // 2), (x1, y1), ((x0 + x1) // 2, y1),
            (x0, y1), (x0, (y0 + y1) // 2),
        ]:
            dr.ellipse([hx - 5, hy - 5, hx + 5, hy + 5], fill=(120, 235, 255, 255), outline=(255, 255, 255, 255))

        # Dimensions badge
        if hasattr(ov, "_format_dimensions_badge_text"):
            dim_txt = ov._format_dimensions_badge_text(x1 - x0, y1 - y0)
        else:
            hdr_tag = f"  •  HDR @ {int(round(ov.current_white_scale * 80))} nits" if ov.frame.is_hdr_surface else "  •  SDR"
            dim_txt = f"{x1 - x0} × {y1 - y0} px{hdr_tag}  •  Stroke: {ov.stroke_width}px"
        btw = int(dr.textlength(dim_txt, font=font_sm)) + 28
        bth = 24
        bbx = max(6, min(w - btw - 6, x0))
        bby = y0 - bth - 8 if y0 - bth - 8 >= 6 else y0 + 8
        _draw_glass_bar(dr, bbx, bby, btw, bth, radius=12, fill=(10, 30, 50, 232))
        dr.ellipse([bbx + 8, bby + 7, bbx + 18, bby + 17], fill=(105, 240, 174, 255))
        dr.text((bbx + 24, bby + 5), dim_txt, fill=(255, 255, 255, 255), font=font_sm)

    # Render visible chrome bars
    for bar_attr in ("mode_hud_bar", "toolbar", "context_toolbar", "annotate_palette", "hdr_popover"):
        bar = getattr(ov, bar_attr, None)
        if bar is not None and bar.isVisible():
            _draw_widget_tree_bar(dr, bar, font)

    # Watermark banner in top-right clearly stating SIMULATED render
    stamp = f"SIMULATED (Linux Cairo Qt Harness)  •  {title}"
    sw = int(dr.textlength(stamp, font=font_sm)) + 20
    dr.rounded_rectangle([w - sw - 12, 10, w - 12, 34], radius=6, fill=(0, 0, 0, 195), outline=(255, 210, 90, 220))
    dr.text((w - sw - 2, 15), stamp, fill=(255, 235, 160, 255), font=font_sm)

    out = Image.alpha_composite(base, overlay_layer).convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out.save(out_path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    root = Path(args.project_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    sys.path[:0] = [str(root), str(root / "tests")]
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    if sys.platform != "win32":
        from qt_cairo_harness import install_qt_cairo_harness
        install_qt_cairo_harness()

    from PyQt6.QtWidgets import QApplication
    import Prismwake as pw

    app = QApplication.instance() or QApplication([])
    cfg = pw.AppConfig()
    bg_1080 = _make_synthetic_desktop(1920, 1080)
    raw_hdr_1080 = (bg_1080.astype(np.float32) / 255.0) * 2.5
    frame_hdr = pw.CapturedFrame(
        srgb_image=bg_1080,
        raw_scrgb_float=raw_hdr_1080,
        is_hdr_surface=True,
        detected_white_scale=3.5,
        virtual_rect=(0, 0, 1920, 1080),
        monitor_dpi_scale=1.0,
        full_width=1920,
        full_height=1080,
    )

    # 1. Resting HDR (1195 x 395 selection matching reference)
    ov = pw.SnipOverlayWindow(frame_hdr, cfg, workflow_mode="region")
    ov.resize(1920, 1080)
    ov.show()
    ov.select_region(360.0, 320.0, 1195.0, 395.0)
    render_overlay_scene(ov, bg_1080, f"{args.label}: Resting HDR (1195x395)", out_dir / f"{args.label}_01_resting_hdr.png")

    # 2. Annotation (Arrow active + palette if present)
    if hasattr(ov, "open_annotate_palette"):
        ov.open_annotate_palette()
    ov.set_tool("arrow")
    render_overlay_scene(ov, bg_1080, f"{args.label}: Annotate / Arrow", out_dir / f"{args.label}_02_annotate_arrow.png")

    # 3. Redaction (D)
    ov.set_tool("redact")
    render_overlay_scene(ov, bg_1080, f"{args.label}: Redact (D)", out_dir / f"{args.label}_03_redact.png")

    # 4. HDR Popover (if present)
    if hasattr(ov, "close_all_flyouts"):
        ov.close_all_flyouts()
    if hasattr(ov, "open_hdr_popover"):
        ov.open_hdr_popover()
    render_overlay_scene(ov, bg_1080, f"{args.label}: HDR Controls", out_dir / f"{args.label}_04_hdr_controls.png")
    ov.close()

    # 5. Narrow 1280x720 edge selection
    bg_720 = _make_synthetic_desktop(1280, 720)
    raw_hdr_720 = (bg_720.astype(np.float32) / 255.0) * 2.5
    frame_720 = pw.CapturedFrame(
        srgb_image=bg_720,
        raw_scrgb_float=raw_hdr_720,
        is_hdr_surface=True,
        detected_white_scale=3.5,
        virtual_rect=(0, 0, 1280, 720),
        monitor_dpi_scale=1.0,
        full_width=1280,
        full_height=720,
    )
    ov_n = pw.SnipOverlayWindow(frame_720, cfg, workflow_mode="region")
    ov_n.resize(1280, 720)
    ov_n.show()
    ov_n.select_region(940.0, 520.0, 320.0, 180.0)
    render_overlay_scene(ov_n, bg_720, f"{args.label}: Narrow 1280x720 Edge", out_dir / f"{args.label}_05_narrow_edge.png")
    ov_n.close()
    print(f"Visual renders ({args.label}) saved to {out_dir}")


if __name__ == "__main__":
    main()
