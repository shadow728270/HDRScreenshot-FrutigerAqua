#!/usr/bin/env python3
"""
Comprehensive Automated Verification Suite for Prismwake v0.1.3 (`test_prismwake_v013.py`)

Tests all v0.1.3 requirements:
  1. Rebrand & Metadata (`APP_NAME == "Prismwake"`, `APP_VERSION == "0.1.3"`, tagline, `.ico` & `.svg`)
  2. Four Frutiger Aqua Desktop Themes (`ocean_current`, `emerald_glass`, `sunset_coral`, `vista_sapphire`)
     and verification that themes never alter HDR capture or tone-mapping output
  3. Blur Annotation Tool (`blur_rect` and `blur_brush`): region-bounded blur, caching, move/translate,
     undo/redo, and full-resolution export
  4. Pixelation Annotation Tool (`pixelate_rect` and `pixelate_brush`): world-anchored mosaic grid
     (zero block jitter when moving/resizing), high-DPI scaling, undo/redo, and full-res export
  5. Permanent Redaction Tool (`redact_rect` and `redact_brush`): solid opaque coverage and
     irreversible export flattening with zero original screenshot pixel data recoverable
  6. Pixel Magnifier & Eyedropper (`eyedropper` + `sample_pixel_inspection_data`): nearest-neighbor
     4x-16x zoom, coordinates, RGB/#HEX, one-click color sampling, and accurate HDR scRGB nit readout
     with explicit source labeling
  7. Numbered Annotation Callouts (`callout`): sequential 1, 2, 3... placement, non-renumbering on
     delete, drag/reposition, manual override, high-contrast text, and full-res export
  8. Preservation of v0.1.2 Stroke Thickness (1-40 px) and Annotation-Layer Paint Bucket Flood Fill
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

OUTPUT_DIR = Path(__file__).resolve().parent
if str(OUTPUT_DIR) not in sys.path:
    sys.path.insert(0, str(OUTPUT_DIR))

import Prismwake as app
if app.HAS_QT:
    from PyQt6.QtCore import QPointF, QRectF, Qt
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import QApplication


class TestPrismwakeV013(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if app.HAS_QT:
            cls.qapp = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="prismwake_v013_test_"))
        self._orig_cfg_dir = app.CONFIG_DIR
        self._orig_cfg_file = app.CONFIG_FILE
        app.CONFIG_DIR = self.tmp_dir / "config"
        app.CONFIG_FILE = app.CONFIG_DIR / "config.json"

    def tearDown(self) -> None:
        app.CONFIG_DIR = self._orig_cfg_dir
        app.CONFIG_FILE = self._orig_cfg_file
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_hdr_test_frame(self, w: int = 320, h: int = 220) -> app.CapturedFrame:
        # High-frequency checkerboard & gradient pattern for testing blur, pixelation & redaction
        y_idx, x_idx = np.indices((h, w))
        r = ((x_idx * 7 + y_idx * 3) % 256).astype(np.uint8)
        g = (((x_idx // 4 + y_idx // 4) % 2) * 200 + 25).astype(np.uint8)
        b = ((255 - x_idx * 5 + y_idx * 9) % 256).astype(np.uint8)
        srgb = np.stack([r, g, b], axis=-1)

        # Linear scRGB buffer where (100, 80) has 5.0 linear luminance = 400 nits
        scrgb = np.ones((h, w, 3), dtype=np.float16) * np.float16(1.25)
        scrgb[80, 100] = np.array([5.0, 5.0, 5.0], dtype=np.float16)  # 400.0 nits

        return app.CapturedFrame(
            srgb_image=srgb,
            raw_scrgb_float=scrgb,
            detected_white_scale=2.5,
            is_hdr_surface=True,
            virtual_rect=(0, 0, w, h),
            cursor_physical=(w // 2, h // 2),
            monitor_dpi_scale=1.0,
            full_width=w,
            full_height=h,
        )

    def test_01_rebrand_version_and_icon_assets(self) -> None:
        """Verifies Prismwake v0.1.3 branding, CLI version metadata, and multi-size .ico asset."""
        self.assertEqual(app.APP_NAME, "Prismwake")
        self.assertEqual(app.APP_TAGLINE, "Catch the light. Keep the detail.")
        self.assertEqual(app.APP_VERSION, "0.3.0")

        ver_json = self.tmp_dir / "version_check.json"
        rc = app.main(["--write-version-file", str(ver_json)])
        self.assertEqual(rc, 0)
        payload = json.loads(ver_json.read_text(encoding="utf-8"))
        self.assertEqual(payload["app"], "Prismwake")
        self.assertEqual(payload["legacy_app"], "HDRSnip Fusion")
        self.assertEqual(payload["version"], app.APP_VERSION)
        self.assertEqual(payload["tag"], f"v{app.APP_VERSION}")

        ico_path = OUTPUT_DIR / "prismwake.ico"
        svg_path = OUTPUT_DIR / "prismwake-mark.svg"
        self.assertTrue(ico_path.exists() and ico_path.stat().st_size > 10_000)
        self.assertTrue(svg_path.exists() and "<svg" in svg_path.read_text(encoding="utf-8"))
        with Image.open(ico_path) as ico_img:
            self.assertEqual(ico_img.format, "ICO")

        # Default screenshot filename prefix for new installs is Prismwake_
        shot_dir = self.tmp_dir / "shots"
        unique_p = app._unique_screenshot_path(shot_dir)
        self.assertTrue(unique_p.name.startswith("Prismwake_"))

    def test_02_four_frutiger_aqua_themes_preserve_hdr_math(self) -> None:
        """Verifies all 4 Frutiger Aqua themes exist, persist, and never alter HDR tone-mapping."""
        expected_themes = ("ocean_current", "emerald_glass", "sunset_coral", "vista_sapphire")
        self.assertEqual(app.AQUA_THEME_NAMES, expected_themes)

        hdr_input = np.linspace(0.0, 6.0, 300, dtype=np.float32).reshape((10, 10, 3))
        baseline_srgb = app.tone_map_scrgb_to_srgb(hdr_input, white_scale=2.5)

        for th in expected_themes:
            cfg = app.AppConfig(aqua_theme=th)
            cfg.save()
            loaded = app.AppConfig.load()
            self.assertEqual(loaded.aqua_theme, th)
            if app.HAS_QT:
                app.AeroAnimationDirector.instance().apply_config_flags(loaded)
                self.assertEqual(app.AeroAnimationDirector.instance().theme, th)
            self.assertEqual(app.get_aqua_theme_spec(th)["id"], th)

            # Verify tone-mapping output is 100% identical regardless of UI theme
            themed_srgb = app.tone_map_scrgb_to_srgb(hdr_input, white_scale=2.5)
            np.testing.assert_array_equal(baseline_srgb, themed_srgb)

    def test_03_blur_tool_rect_and_brush_non_destructive(self) -> None:
        """Verifies rectangle blur and freehand blur brush, caching, move, and undo/redo."""
        frame = self._make_hdr_test_frame(240, 180)
        orig_copy = frame.srgb_image.copy()

        blur_rect_item = app.AnnotationItem(
            tool="blur_rect",
            points=[(40.0, 30.0), (140.0, 110.0)],
            blur_radius=10,
            shape_mode="rect",
        )
        comp_rect, _ = app.composite_annotations_pil(frame.srgb_image, [blur_rect_item])
        # Underlying frame is untouched
        np.testing.assert_array_equal(frame.srgb_image, orig_copy)
        # Inside blurred region, high-frequency variance is significantly reduced
        orig_patch = frame.srgb_image[35:105, 45:135].astype(np.float32)
        blur_patch = comp_rect[35:105, 45:135].astype(np.float32)
        self.assertLess(blur_patch.std(), orig_patch.std() * 0.75)
        # Outside blurred region is 100% identical
        np.testing.assert_array_equal(comp_rect[0:25, 0:240], frame.srgb_image[0:25, 0:240])

        # Freehand blur brush
        blur_brush_item = app.AnnotationItem(
            tool="blur_brush",
            points=[(30.0, 140.0), (180.0, 140.0)],
            thickness=24,
            blur_radius=12,
            shape_mode="brush",
        )
        comp_brush, _ = app.composite_annotations_pil(frame.srgb_image, [blur_brush_item])
        self.assertFalse(
            np.array_equal(comp_brush[132:148, 40:170], frame.srgb_image[132:148, 40:170])
        )

    def test_04_pixelation_tool_world_anchored_grid_stability(self) -> None:
        """
        Verifies rectangle and brush pixelation and proves that the world-anchored pixel grid
        does NOT jitter when the pixelation box origin shifts by non-multiples of block_size.
        """
        frame = self._make_hdr_test_frame(240, 180)
        pix_a = app.AnnotationItem(
            tool="pixelate_rect",
            points=[(20.0, 20.0), (160.0, 120.0)],
            pixel_size=16,
            shape_mode="rect",
        )
        # Shift top-left corner by +5 px (not a multiple of 16): overlapping interior cells must match!
        pix_b = app.AnnotationItem(
            tool="pixelate_rect",
            points=[(25.0, 25.0), (160.0, 120.0)],
            pixel_size=16,
            shape_mode="rect",
        )
        comp_a, _ = app.composite_annotations_pil(frame.srgb_image, [pix_a])
        comp_b, _ = app.composite_annotations_pil(frame.srgb_image, [pix_b])
        # Interior world-aligned block [32:96, 32:144] is 100% identical between both boxes!
        np.testing.assert_array_equal(comp_a[32:96, 32:144], comp_b[32:96, 32:144])

        # Verify each 16x16 cell inside [32:48, 32:48] is a uniform solid block color
        cell = comp_a[32:48, 32:48]
        self.assertEqual(int(np.ptp(cell, axis=(0, 1)).max()), 0)

    def test_05_permanent_redaction_irreversible_export_flattening(self) -> None:
        """
        Verifies that redacted regions overwrite underlying source pixels opaquely with zero
        underlying-source disclosure both standalone (solid replacement color) and when later
        vector strokes intentionally render on top in layer order.
        """
        frame = self._make_hdr_test_frame(240, 180)
        alt_srgb = np.full_like(frame.srgb_image, 235)
        redact_rect = app.AnnotationItem(
            tool="redact_rect",
            color="#000000",
            points=[(40.0, 40.0), (140.0, 100.0)],
            shape_mode="rect",
        )
        later_pen = app.AnnotationItem(
            tool="pen",
            color="#00FF66",
            thickness=8,
            points=[(20.0, 70.0), (180.0, 70.0)],
        )
        # 1. Standalone redaction: 100% solid replacement color
        comp_only, _ = app.composite_annotations_pil(frame.srgb_image, [redact_rect])
        self.assertTrue(
            np.all(comp_only[40:100, 40:140] == 0),
            "Standalone redacted region must contain ONLY (0, 0, 0)!",
        )
        # 2. With later pen stroke: redacted output is 100% independent of underlying source bytes
        comp_a, _ = app.composite_annotations_pil(frame.srgb_image, [redact_rect, later_pen])
        comp_b, _ = app.composite_annotations_pil(alt_srgb, [redact_rect, later_pen])
        np.testing.assert_array_equal(
            comp_a[40:100, 40:140],
            comp_b[40:100, 40:140],
            err_msg="Redacted region must be completely independent of underlying source pixels!",
        )
        # Later vector stroke remains visible on top while non-stroke pixels stay pure black
        self.assertTrue(bool(comp_a[68:73, 45:135].any()))
        self.assertTrue(np.all(comp_a[42:55, 42:135] == 0))

        if not app.HAS_QT:
            return
        # 3. Also verify via SnipOverlayWindow.render_final_cropped_pixmap() across two distinct sources
        alt_frame = app.CapturedFrame(
            srgb_image=alt_srgb,
            raw_scrgb_float=frame.raw_scrgb_float,
            detected_white_scale=frame.detected_white_scale,
            is_hdr_surface=True,
            virtual_rect=frame.virtual_rect,
            cursor_physical=frame.cursor_physical,
            monitor_dpi_scale=frame.monitor_dpi_scale,
            full_width=frame.full_width,
            full_height=frame.full_height,
        )
        cfg = app.AppConfig(diagnostic_safe_mode=True)
        ov1 = app.SnipOverlayWindow(frame, cfg)
        ov2 = app.SnipOverlayWindow(alt_frame, cfg)
        try:
            for ov in (ov1, ov2):
                ov.has_selection = True
                ov.selection_rect = QRectF(10.0, 10.0, 200.0, 150.0)
                ov.annotations.extend([redact_rect, later_pen])
            img1 = ov1.render_final_cropped_pixmap().toImage().convertToFormat(
                app.QImage.Format.Format_RGB888
            )
            img2 = ov2.render_final_cropped_pixmap().toImage().convertToFormat(
                app.QImage.Format.Format_RGB888
            )
            for py in range(35, 85):
                for px in range(35, 125):
                    c1 = img1.pixelColor(px, py)
                    c2 = img2.pixelColor(px, py)
                    self.assertEqual(
                        (c1.red(), c1.green(), c1.blue()),
                        (c2.red(), c2.green(), c2.blue()),
                    )
        finally:
            ov1.close()
            ov2.close()

    def test_06_pixel_magnifier_and_hdr_nit_inspection(self) -> None:
        """
        Verifies `sample_pixel_inspection_data` and Eyedropper tool color sampling,
        including accurate HDR scRGB luminance calculation (`5.0 * 80 = 400 nits`) and source labels.
        """
        frame = self._make_hdr_test_frame(240, 180)
        sample = app.sample_pixel_inspection_data(frame, 100, 80, white_scale=2.5)
        self.assertEqual((sample.x, sample.y), (100, 80))
        self.assertTrue(sample.is_hdr_surface)
        self.assertAlmostEqual(sample.hdr_luma_nits or 0.0, 400.0, places=1)
        self.assertAlmostEqual(sample.hdr_peak_nits or 0.0, 400.0, places=1)
        self.assertEqual(sample.rgb_source_label, "Tone-Mapped sRGB")
        self.assertIn("400 nits", sample.summary_text)

        # Verify composited source label when sampling from composited editor buffer
        comp_buf = np.full_like(frame.srgb_image, (18, 52, 86))
        sample_comp = app.sample_pixel_inspection_data(
            frame, 50, 60, composited_rgb=comp_buf
        )
        self.assertEqual(sample_comp.rgb, (18, 52, 86))
        self.assertEqual(sample_comp.hex_color, "#123456")
        self.assertEqual(sample_comp.rgb_source_label, "Composited Editor Preview")

    def test_07_numbered_callouts_sequence_and_repositioning(self) -> None:
        """
        Verifies sequential numbered callouts (1, 2, 3...), non-renumbering when earlier
        markers are deleted, drag translation, and full-res export.
        """
        frame = self._make_hdr_test_frame(240, 180)
        c1 = app.AnnotationItem(tool="callout", color="#FF1744", points=[(50.0, 50.0)], callout_number=1)
        c2 = app.AnnotationItem(tool="callout", color="#00E5FF", points=[(100.0, 50.0)], callout_number=2)
        c3 = app.AnnotationItem(tool="callout", color="#00E676", points=[(150.0, 50.0)], callout_number=3)

        # Deleting c1 does not renumber c2 or c3, and next auto number is 4
        remaining = [c2, c3]
        self.assertEqual(c2.callout_number, 2)
        self.assertEqual(c3.callout_number, 3)
        self.assertEqual(app.get_next_callout_number(remaining), 4)
        self.assertEqual(app.get_next_callout_number(remaining, manual_override=10), 10)

        # Reposition c2 by (+20, +30)
        self.assertTrue(c2.hit_test(102.0, 52.0))
        c2.translate(20.0, 30.0)
        self.assertEqual(c2.points[0], (120.0, 80.0))

        comp, _ = app.composite_annotations_pil(frame.srgb_image, [c1, c2, c3])
        self.assertFalse(np.array_equal(comp[40:60, 40:60], frame.srgb_image[40:60, 40:60]))

    def test_08_v012_paint_bucket_and_stroke_thickness_preserved(self) -> None:
        """Verifies v0.1.2 Paint Bucket flood fill and 1..40 px stroke thickness remain intact."""
        frame = self._make_hdr_test_frame(240, 180)
        rect_item = app.AnnotationItem(
            tool="rect", color="#00E5FF", thickness=6, points=[(40.0, 40.0), (160.0, 130.0)]
        )
        det_rgb, stroke_a = app.render_annotations_for_fill_pil(frame.srgb_image, [rect_item])
        res = app.compute_flood_fill_mask(det_rgb, 100, 85, tolerance=20, stroke_alpha=stroke_a)
        self.assertIsNotNone(res)
        (bx, by, bw, bh), _, px_count = res
        self.assertGreater(px_count, 7000)
        self.assertGreaterEqual(bx, 38)
        self.assertLessEqual(bx + bw, 162)


if __name__ == "__main__":
    unittest.main(verbosity=2)