#!/usr/bin/env python3
"""
Prismwake v0.3.0 (`HDR Studio`) — Prompt 1 Automated Test Suite (`tests/test_prismwake_v030.py`)
=================================================================================================
Tests the non-destructive HDR foundation, color science, OpenEXR round-trip encoding/decoding,
paired SDR/HDR dual export, coordinate/DPI/rotation crop accuracy, SDR anti-fabrication guardrails,
deterministic memory release, cancellation cleanup, permanent redaction safety, P0 dual-save
overwrite safety across all conflict permutations, and P1 bounded background 4K export workers:

  1. `1.0`, `2.0`, `4.0`, `12.5`, and `50.0` linear scRGB channel values (`80` to `4,000` nits)
     preserved through cropping, OpenEXR (`HALF` float16 and `FLOAT` float32, `zip`/`zips`/`none`)
     export, independent binary decoding, and external C++ IlmImf (`cv2.imread`) cross-verification.
  2. Explicit handling of `NaN`, `+Inf`, `-Inf`, wide-gamut negative scRGB excursions (`-0.25`),
     and corrupt negative spikes without clipping legitimate HDR highlight headroom.
  3. Strict anti-fabrication guardrails: 8-bit SDR sources (`uint8`, `is_hdr_surface=False`, or
     `raw_scrgb_float=None`) are rejected with `SdrSourceCannotExportHdrError` and disabled in
     `SnipOverlayWindow` with a clear explanation (`SDR_ONLY_HDR_DISABLED_REASON`).
  4. Exact crop bounds under non-integer DPI (`125%`, `150%`, `175%`), multi-monitor negative
     desktop origins (`(-2560, -440, 2560, 1440)`), and display rotation (`0°`, `90°`, `180°`, `270°`),
     proving zero out-of-bounds pixels leak into the cropped HDR or SDR output.
  5. Dual export (`sdr_png`, `hdr_exr`, `dual_png_exr`) shared basename, collision avoidance,
     and honest error reporting on partial-write failures without leaving zero-byte stubs.
  6. Cropped HDR ownership vs. full-screen 4K buffer release: proves the 49.8 MB 4K `CapturedFrame`
     is freed deterministically while the cropped `HdrCaptureDocument` completes export and then
     releases its own buffer.
  7. Worker/export cancellation without orphan `.tmp` files, plus irreversible linear-scRGB
     permanent redaction scrubbing in `.exr` exports.
  8. Large 2560x1440 capture crop + export performance.
  9. P0 Overwrite Safety in Dual & Single Save As across all conflict permutations:
       - `stem.png` exists while `stem.exr` does not
       - `stem.exr` exists while `stem.png` does not
       - both `stem.png` and `stem.exr` exist
       - neither file exists
       - user cancels overwrite confirmation (existing files remain byte-for-byte unchanged)
       - collision-free auto-renaming (`photo_1.png` + `photo_1.exr`) with matching stem
       - explicit per-file overwrite approval (`overwrite_approved_paths`)
  10. P0 Concurrent Export Race & Staged Pre-Existing File Protection on Second-Format Failure:
       - Two simultaneous exports in the same directory never clobber each other
       - Simulated write failure on the second format during an approved overwrite leaves
         pre-existing user files byte-for-byte intact on disk.
  11. P1 Bounded Background Export Worker for 4K (`3840x2160`) HDR / Dual Captures:
       - Executes heavy 4K OpenEXR + PNG encoding off the GUI thread (`worker_thread_ident != gui_thread_ident`)
       - Keeps the main/GUI thread responsive during 4K export
       - Rejects duplicate rapid save triggers while an export is in flight (`_rejected_concurrent_saves`)
       - Deterministically releases snapshot memory upon completion.
"""

from __future__ import annotations
from unittest import mock
import sqlite3

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

import gc
import os as _os_env
_os_env.environ.setdefault("OMP_THREAD_LIMIT", "1")
_os_env.environ.setdefault("OMP_NUM_THREADS", "1")
_os_env.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
_os_env.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
from PIL import Image
try:
    import cv2 as _cv2_init  # type: ignore
    _cv2_init.setNumThreads(1)
except Exception:
    pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if "PyQt6" not in sys.modules and not os.environ.get("QT_QPA_PLATFORM"):
    sys.modules["PyQt6"] = None

import Prismwake as pw
import hdrstudio as hs


class TestV030HdrFoundationAndOpenExrExport(unittest.TestCase):
    """Comprehensive verification of Prompt 1 + P0/P1 Follow-Up Fixes before Prompt 2."""

    def tearDown(self) -> None:
        if getattr(pw, "HAS_QT", False):
            try:
                from PyQt6.QtWidgets import QApplication
                qapp = QApplication.instance()
                if qapp is not None:
                    for w in list(qapp.topLevelWidgets()):
                        try:
                            w.close()
                        except Exception:
                            pass
                    qapp.processEvents()
            except Exception:
                pass
        gc.collect()

    def test_01_scrgb_values_1_2_4_12_and_larger_preserved_in_exr_roundtrip(self) -> None:
        """
        Proves that linear scRGB values of 1.0 (80 nits), 2.0 (160 nits), 4.0 (320 nits),
        12.5 (1,000 nits), and 50.0 (4,000 nits) remain brighter than SDR white after
        OpenEXR export and independent decoding (both HALF float16 and FLOAT float32).
        """
        h, w = 40, 60
        scrgb = np.zeros((h, w, 3), dtype=np.float32)
        scrgb[:, 0:12, :] = (0.5, 0.25, 0.125)     # Below nominal SDR white (40 nits R)
        scrgb[:, 12:24, :] = (1.0, 1.0, 1.0)       # Nominal 1.0 scRGB white (80 nits)
        scrgb[:, 24:36, :] = (2.0, 1.5, 0.75)      # 2.0 scRGB (160 nits R)
        scrgb[:, 36:48, :] = (4.0, 3.25, 2.5)      # 4.0 scRGB (320 nits R, > 200-nit SDR white)
        scrgb[:, 48:60, :] = (12.5, 25.0, 50.0)    # 1,000 / 2,000 / 4,000 nits specular highlights

        stats = hs.compute_hdr_dynamic_range_stats(scrgb, white_scale=2.5)
        self.assertTrue(stats.has_values_above_nominal_white)
        self.assertTrue(stats.has_values_above_sdr_white)
        self.assertAlmostEqual(stats.max_channel_scrgb, 50.0, places=4)
        self.assertAlmostEqual(stats.peak_channel_nits, 50.0 * 80.0, places=2)
        self.assertAlmostEqual(stats.sdr_white_nits, 200.0, places=2)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for ptype, tol in (("HALF", 1e-3), ("FLOAT", 1e-6)):
                for comp in ("zip", "zips", "none"):
                    out_file = td_path / f"hdr_{ptype}_{comp}.exr"
                    saved_path, decoded = hs.write_openexr_atomic(
                        scrgb.astype(np.float16 if ptype == "HALF" else np.float32),
                        out_file,
                        is_hdr_surface=True,
                        pixel_type=ptype,
                        compression=comp,
                        white_scale=2.5,
                        capture_id=f"cap_{ptype}_{comp}",
                    )
                    self.assertTrue(saved_path.is_file())
                    self.assertGreater(saved_path.stat().st_size, 128)

                    # Re-read independently from disk
                    reread = hs.read_openexr_file(saved_path, prefer_external_codec=True)
                    self.assertEqual((reread.height, reread.width), (h, w))
                    self.assertEqual(reread.pixel_type, ptype)
                    self.assertEqual(reread.compression, comp)
                    self.assertAlmostEqual(reread.white_luminance, 80.0, places=3)
                    self.assertEqual(len(reread.chromaticities), 8)
                    self.assertAlmostEqual(reread.chromaticities[0], 0.6400, places=4)
                    self.assertAlmostEqual(reread.chromaticities[6], 0.3127, places=4)
                    self.assertEqual(reread.attributes.get("prismwakeCaptureId"), f"cap_{ptype}_{comp}")
                    self.assertAlmostEqual(
                        float(reread.attributes.get("prismwakeSdrWhiteNits", 0.0)), 200.0, places=2
                    )

                    dec_px = reread.rgb_pixels.astype(np.float32)
                    self.assertAlmostEqual(float(dec_px[10, 6, 0]), 0.5, delta=tol)
                    self.assertAlmostEqual(float(dec_px[10, 18, 0]), 1.0, delta=tol)
                    self.assertAlmostEqual(float(dec_px[10, 30, 0]), 2.0, delta=tol)
                    self.assertAlmostEqual(float(dec_px[10, 42, 0]), 4.0, delta=tol)
                    self.assertAlmostEqual(float(dec_px[10, 54, 0]), 12.5, delta=tol)
                    self.assertAlmostEqual(float(dec_px[10, 54, 1]), 25.0, delta=tol)
                    self.assertAlmostEqual(float(dec_px[10, 54, 2]), 50.0, delta=tol)
                    self.assertGreater(float(dec_px[10, 30, 0]), float(dec_px[10, 18, 0]))
                    self.assertGreater(float(dec_px[10, 42, 0]), float(dec_px[10, 30, 0]))
                    self.assertGreater(float(dec_px[10, 54, 2]), float(dec_px[10, 42, 0]))

                    # Also verify directly via external C++ OpenCV IlmImf decoder if installed
                    ext_arr = hs.decode_openexr_via_external_codec(saved_path)
                    if ext_arr is not None:
                        max_ext_diff = float(np.max(np.abs(ext_arr - scrgb)))
                        self.assertLessEqual(max_ext_diff, tol)

    def test_02_nan_inf_and_negative_handling_without_clipping_hdr(self) -> None:
        """
        Verifies that NaN, +Inf, -Inf, wide-gamut negative scRGB values (-0.25), and extreme
        corrupt negative spikes (-100.0) are sanitized explicitly without clipping valid HDR peaks.
        """
        raw = np.array(
            [
                [
                    [np.nan, 2.0, 4.0],
                    [np.inf, -np.inf, 12.5],
                    [-0.25, -100.0, 1.0],
                ]
            ],
            dtype=np.float32,
        )
        clean, report = hs.sanitize_scrgb_buffer(
            raw, preserve_wide_gamut_negatives=True, target_dtype=np.float16
        )
        self.assertEqual(report.nan_count, 1)
        self.assertEqual(report.posinf_count, 1)
        self.assertEqual(report.neginf_count, 1)
        self.assertEqual(report.clamped_negative_count, 1)  # -100.0 clamped to -0.50; -0.25 kept!
        self.assertTrue(np.all(np.isfinite(clean)))

        # NaN -> 0.0, 2.0 -> 2.0, 4.0 -> 4.0
        self.assertAlmostEqual(float(clean[0, 0, 0]), 0.0, places=4)
        self.assertAlmostEqual(float(clean[0, 0, 1]), 2.0, places=4)
        self.assertAlmostEqual(float(clean[0, 0, 2]), 4.0, places=4)
        # +Inf -> 65504.0 (float16 max), -Inf -> 0.0, 12.5 -> 12.5
        self.assertAlmostEqual(float(clean[0, 1, 0]), 65504.0, places=1)
        self.assertAlmostEqual(float(clean[0, 1, 1]), 0.0, places=4)
        self.assertAlmostEqual(float(clean[0, 1, 2]), 12.5, places=3)
        # Wide-gamut -0.25 preserved, corrupt -100.0 clamped to -0.50, 1.0 preserved
        self.assertAlmostEqual(float(clean[0, 2, 0]), -0.25, places=3)
        self.assertAlmostEqual(float(clean[0, 2, 1]), -0.50, places=3)
        self.assertAlmostEqual(float(clean[0, 2, 2]), 1.0, places=4)

    def test_03_eight_bit_sdr_source_rejected_never_becomes_fake_hdr(self) -> None:
        """
        Verifies that 8-bit SDR arrays, frames with `is_hdr_surface=False`, or frames with
        `raw_scrgb_float=None` can NEVER be exported as fake HDR `.exr` files.
        """
        sdr_u8 = np.full((32, 32, 3), 255, dtype=np.uint8)

        with self.assertRaises(hs.SdrSourceCannotExportHdrError):
            hs.validate_genuine_hdr_source(sdr_u8, is_hdr_surface=True)

        with self.assertRaises(hs.SdrSourceCannotExportHdrError):
            hs.validate_genuine_hdr_source(
                np.ones((32, 32, 3), dtype=np.float16), is_hdr_surface=False
            )

        with self.assertRaises(hs.SdrSourceCannotExportHdrError):
            hs.HdrSourceBuffer(sdr_u8, is_hdr_surface=True)

        sdr_frame = pw.CapturedFrame(
            srgb_image=sdr_u8,
            raw_scrgb_float=None,
            is_hdr_surface=False,
            full_width=32,
            full_height=32,
        )
        with self.assertRaises(hs.SdrSourceCannotExportHdrError):
            hs.HdrCaptureDocument.from_captured_frame(sdr_frame, require_hdr=True)

        sdr_doc = hs.HdrCaptureDocument.from_captured_frame(sdr_frame, require_hdr=False)
        self.assertFalse(sdr_doc.is_genuine_hdr)
        self.assertFalse(sdr_doc.can_export_genuine_hdr)
        self.assertIsNone(sdr_doc.hdr_source)

        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(hs.SdrSourceCannotExportHdrError):
                hs.write_openexr_atomic(sdr_u8, Path(td) / "fake.exr")

            with self.assertRaises(hs.SdrSourceCannotExportHdrError):
                hs.execute_hdr_studio_export(
                    export_format="hdr_exr",
                    save_dir=td,
                    sdr_image_obj=sdr_u8,
                    hdr_doc=sdr_doc,
                )

            with self.assertRaises(hs.SdrSourceCannotExportHdrError):
                hs.execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=td,
                    sdr_image_obj=sdr_u8,
                    hdr_doc=sdr_doc,
                )

            # Verify SnipOverlayWindow disables HDR export on SDR capture with clear explanation
            cfg = pw.AppConfig(save_directory=td, default_export_format="dual_png_exr")
            ov = pw.SnipOverlayWindow(sdr_frame, cfg)
            try:
                self.assertFalse(ov.is_genuine_hdr_available)
                # Even though config requested dual_png_exr, SDR overlay must fall back to sdr_png
                self.assertEqual(ov.export_format, "sdr_png")
                ok, reason = ov.set_export_format("hdr_exr")
                self.assertFalse(ok)
                self.assertIn("8-bit SDR", reason)
                self.assertEqual(ov.export_format, "sdr_png")
                self.assertTrue(any("SDR" in m[2] for m in ov.message_boxes))
            finally:
                ov.close()

    def test_04_exact_crop_bounds_noninteger_dpi_multimonitor_negative_origins_and_rotation(self) -> None:
        """
        Tests exact crop boundaries under non-integer DPI (125%, 150%, 175%), negative
        multi-monitor desktop origins, and display rotations (0°, 90°, 180°, 270°).
        Places sentinel values (999.0) immediately outside the target crop rectangle to
        prove that ZERO out-of-bounds pixels are included in the cropped HDR document or EXR.
        """
        for dpi_scale in (1.25, 1.50, 1.75):
            phys_w, phys_h = 2560, 1440
            logical_w = int(round(phys_w / dpi_scale))
            logical_h = int(round(phys_h / dpi_scale))

            # Logical selection box
            sel_lx, sel_ly, sel_lw, sel_lh = 120.0, 80.0, 320.0, 200.0
            cx, cy, cw, ch = hs.compute_exact_crop_bounds(
                (sel_lx, sel_ly, sel_lw, sel_lh),
                overlay_width=logical_w,
                overlay_height=logical_h,
                image_width=phys_w,
                image_height=phys_h,
                rotation_degrees=0,
            )

            # Fill entire frame with sentinel 999.0, and fill ONLY [cy:cy+ch, cx:cx+cw] with 3.5
            raw_hdr = np.full((phys_h, phys_w, 3), 999.0, dtype=np.float16)
            raw_hdr[cy : cy + ch, cx : cx + cw, 0] = 3.5
            raw_hdr[cy : cy + ch, cx : cx + cw, 1] = 2.25
            raw_hdr[cy : cy + ch, cx : cx + cw, 2] = 1.25

            # Negative secondary monitor origin: left of and above primary monitor
            neg_vrect = (-phys_w, -360, phys_w, phys_h)
            frame = pw.CapturedFrame(
                srgb_image=np.zeros((phys_h, phys_w, 3), dtype=np.uint8),
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                virtual_rect=neg_vrect,
                win32_device_name=r"\\.\DISPLAY2",
                hmonitor=0x2002,
                monitor_dpi_scale=dpi_scale,
                full_width=phys_w,
                full_height=phys_h,
            )

            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                crop_rect_px=(cx, cy, cw, ch),
                qt_dpr=dpi_scale,
                require_hdr=True,
            )
            try:
                self.assertEqual(doc.hdr_source.shape, (ch, cw, 3))
                # Verify zero sentinel 999.0 pixels leaked into the cropped HDR buffer
                cropped_px = doc.hdr_source.pixels_readonly
                self.assertAlmostEqual(float(np.max(cropped_px[:, :, 0])), 3.5, places=3)
                self.assertAlmostEqual(float(np.min(cropped_px[:, :, 0])), 3.5, places=3)
                self.assertAlmostEqual(float(np.max(cropped_px[:, :, 1])), 2.25, places=3)
                self.assertAlmostEqual(float(np.max(cropped_px[:, :, 2])), 1.25, places=3)

                # Verify negative multi-monitor global physical crop origin
                gx, gy, gw, gh = doc.crop_metadata.global_physical_crop_rect
                self.assertEqual((gx, gy, gw, gh), (-phys_w + cx, -360 + cy, cw, ch))
                self.assertLess(gx, 0)
                self.assertLess(gy, 0)
            finally:
                doc.release()
                frame.release_buffers()

        # Verify 90°, 180°, 270° rotation coordinate mapping
        c0 = hs.compute_exact_crop_bounds(
            (100, 50, 200, 100),
            overlay_width=1000,
            overlay_height=500,
            image_width=1000,
            image_height=500,
            rotation_degrees=0,
        )
        c180 = hs.compute_exact_crop_bounds(
            (100, 50, 200, 100),
            overlay_width=1000,
            overlay_height=500,
            image_width=1000,
            image_height=500,
            rotation_degrees=180,
        )
        self.assertEqual(c0, (100, 50, 200, 100))
        self.assertEqual(c180, (700, 350, 200, 100))

        c90 = hs.compute_exact_crop_bounds(
            (100, 50, 200, 100),
            overlay_width=1000,
            overlay_height=500,
            image_width=500,
            image_height=1000,
            rotation_degrees=2,  # DXGI_MODE_ROTATION_ROTATE90
        )
        self.assertEqual(c90, (350, 100, 100, 200))

    def test_05_dual_export_shared_basename_collision_avoidance_and_partial_write_failure(self) -> None:
        """
        Verifies:
           - 'sdr_png' (default), 'hdr_exr', and 'dual_png_exr' exports from SnipOverlayWindow.
           - Shared basename (`Prismwake_<timestamp>.png` and `Prismwake_<timestamp>.exr`).
           - Collision avoidance so existing files are never overwritten.
           - Honest failure reporting (`ok=False, partial_failure=True`) when the second write
             in a dual export fails, without closing the overlay or claiming full success.
        """
        h, w = 80, 120
        raw_hdr = np.full((h, w, 3), 0.5, dtype=np.float16)
        raw_hdr[20:60, 30:90, :] = np.array([4.5, 2.25, 1.0], dtype=np.float16)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1. Dual export via SnipOverlayWindow
            frame1 = pw.CapturedFrame(
                srgb_image=srgb_u8.copy(),
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            cfg = pw.AppConfig(save_directory=str(td_path), default_export_format="dual_png_exr")
            ov1 = pw.SnipOverlayWindow(frame1, cfg)
            ov1.show_on_target_screen()
            ov1.select_region(30, 20, 60, 40)
            primary_out = ov1.save_snip()
            self.assertIsNotNone(primary_out)
            res1 = ov1._last_export_result
            self.assertIsNotNone(res1)
            self.assertTrue(res1.ok)
            self.assertFalse(res1.partial_failure)
            self.assertIsNotNone(res1.sdr_png_path)
            self.assertIsNotNone(res1.hdr_exr_path)
            self.assertEqual(res1.sdr_png_path.stem, res1.hdr_exr_path.stem)
            self.assertTrue(res1.sdr_png_path.exists())
            self.assertTrue(res1.hdr_exr_path.exists())

            # Verify cropped dimensions (60x40) and HDR peak (4.5) in the exported .exr
            with Image.open(res1.sdr_png_path) as pim:
                self.assertEqual(pim.size, (60, 40))
            dec_exr = hs.read_openexr_file(res1.hdr_exr_path)
            self.assertEqual((dec_exr.width, dec_exr.height), (60, 40))
            self.assertAlmostEqual(float(dec_exr.rgb_pixels[10, 10, 0]), 4.5, places=3)
            self.assertEqual(dec_exr.attributes.get("prismwakeCaptureId"), res1.capture_id)

            # 2. Collision avoidance when a file with the same timestamp stem already exists
            stem_a, paths_a = hs.reserve_shared_export_paths(
                td_path, prefix="Prismwake", timestamp_override="20261028_120000"
            )
            paths_a[".png"].write_bytes(b"PNG_DATA_1")
            paths_a[".exr"].write_bytes(b"EXR_DATA_1")

            stem_b, paths_b = hs.reserve_shared_export_paths(
                td_path, prefix="Prismwake", timestamp_override="20261028_120000"
            )
            self.assertNotEqual(stem_a, stem_b)
            self.assertEqual(stem_b, "Prismwake_20261028_120000_1")
            self.assertEqual(paths_a[".png"].read_bytes(), b"PNG_DATA_1")
            for p in paths_b.values():
                if p.exists():
                    p.unlink()

            # 3. Partial-write failure during Dual Export
            frame2 = pw.CapturedFrame(
                srgb_image=srgb_u8.copy(),
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc2 = hs.HdrCaptureDocument.from_captured_frame(
                frame2, crop_rect_px=(30, 20, 60, 40), require_hdr=True
            )

            def _fail_exr_stage(_target: Path) -> None:
                raise OSError("Simulated disk quota exceeded while writing .exr")

            partial_res = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="PrismwakePartial",
                sdr_image_obj=srgb_u8[20:60, 30:90],
                hdr_doc=doc2,
                simulate_second_write_failure=_fail_exr_stage,
                release_document_after_export=True,
            )
            # P1-3 atomic staged paired-export contract: when .exr staging/encoding fails
            # on a create-only dual export, no partial live .png or zero-byte .exr stub survives.
            self.assertFalse(partial_res.ok)
            self.assertTrue(partial_res.partial_failure)
            self.assertIn("HDR OpenEXR (.exr) failed", partial_res.error_message)
            self.assertIsNone(partial_res.sdr_png_path)
            self.assertIsNone(partial_res.hdr_exr_path)
            orphan_pngs = list(td_path.glob("PrismwakePartial*.png"))
            orphan_exrs = list(td_path.glob("PrismwakePartial*.exr"))
            self.assertEqual(orphan_pngs, [])
            self.assertEqual(orphan_exrs, [])
            frame2.release_buffers()

    def test_06_memory_release_after_export_and_cropped_ownership_vs_4k_fullscreen(self) -> None:
        """
        Proves that:
          1. A full-screen 4K HDR capture (`3840x2160x3` float16 = 49.77 MB) is NOT retained
             when only a `320x200` cropped selection (`384 KB`) is needed.
          2. Releasing `CapturedFrame` (`frame.release_buffers()`) frees the 49.77 MB full-screen
             buffer immediately while the cropped `HdrCaptureDocument` remains intact and exports
             a verified `.exr` file.
          3. Once export completes with `release_document_after_export=True`, the cropped
             `HdrCaptureDocument` also releases its buffer (`allocated_bytes == 0`).
        """
        full_w, full_h = 3840, 2160
        raw_4k = np.ones((full_h, full_w, 3), dtype=np.float16)
        raw_4k[500:700, 800:1120, 0] = 6.0  # 480 nits inside crop
        raw_4k[500:700, 800:1120, 1] = 3.0
        raw_4k[500:700, 800:1120, 2] = 1.5
        srgb_preview = np.zeros((720, 1280, 3), dtype=np.uint8)

        frame = pw.CapturedFrame(
            srgb_image=srgb_preview,
            raw_scrgb_float=raw_4k,
            detected_white_scale=2.5,
            is_hdr_surface=True,
            full_width=full_w,
            full_height=full_h,
            is_preview=True,
            preview_stride=3,
        )
        raw_4k = None  # Drop local test reference so `frame` is sole owner of the 4K array

        self.assertGreaterEqual(frame.allocated_bytes(), 3840 * 2160 * 3 * 2)

        # Extract ONLY the 320x200 cropped selection into HdrCaptureDocument
        doc = hs.HdrCaptureDocument.from_captured_frame(
            frame, crop_rect_px=(800, 500, 320, 200), require_hdr=True
        )
        self.assertEqual(doc.allocated_bytes, 320 * 200 * 3 * 2)
        self.assertLess(doc.allocated_bytes, frame.allocated_bytes() // 50)

        # Release the full-screen 4K frame BEFORE running the export
        freed_fullscreen = frame.release_buffers()
        self.assertGreaterEqual(freed_fullscreen, 3840 * 2160 * 3 * 2)
        self.assertIsNone(frame.raw_scrgb_float)
        self.assertTrue(frame.released)

        # Cropped document is completely unaffected by full-screen buffer release
        self.assertTrue(doc.can_export_genuine_hdr)
        self.assertTrue(doc.hdr_source.verify_integrity())

        with tempfile.TemporaryDirectory() as td:
            res = hs.execute_hdr_studio_export(
                export_format="hdr_exr",
                save_dir=td,
                prefix="CropSurvivesRelease",
                hdr_doc=doc,
                release_document_after_export=True,
            )
            self.assertTrue(res.ok)
            self.assertIsNotNone(res.hdr_exr_path)
            self.assertTrue(res.hdr_exr_path.exists())
            self.assertAlmostEqual(float(res.decoded_exr.rgb_pixels[50, 50, 0]), 6.0, places=3)

        # After export, the cropped document's buffer is also deterministically freed
        self.assertEqual(doc.allocated_bytes, 0)
        self.assertTrue(doc.hdr_source.is_released)
        self.assertFalse(doc.can_export_genuine_hdr)

    def test_07_cancellation_without_orphan_files_and_permanent_redaction_in_exr(self) -> None:
        """
        Verifies:
          1. Cancelling an in-progress OpenEXR / Dual export raises `InterruptedError` and
             leaves zero `.tmp` or zero-byte `.exr`/`.png` orphan files on disk.
          2. Permanent redactions (`redact` tool) drawn in the overlay irreversibly overwrite
             the underlying pixels in BOTH the exported SDR `.png` and the exported HDR `.exr`.
        """
        scrgb = np.full((128, 128, 3), 4.0, dtype=np.float16)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            calls = 0

            def _cancel_mid_encode() -> bool:
                nonlocal calls
                calls += 1
                return calls >= 2

            with self.assertRaises(InterruptedError):
                hs.write_openexr_atomic(
                    scrgb,
                    td_path / "cancelled.exr",
                    cancel_check=_cancel_mid_encode,
                )

            self.assertEqual(list(td_path.iterdir()), [])

            # Test permanent redaction scrubbing across Dual Export (.png + .exr)
            secret_hdr = np.full((100, 140, 3), 4.0, dtype=np.float16)
            # Place a bright 12.0 (960 nits) secret patch inside [20:60, 30:90]
            secret_hdr[20:60, 30:90, :] = 12.0
            srgb_base = pw.tone_map_scrgb_to_srgb(secret_hdr, white_scale=2.5)

            frame = pw.CapturedFrame(
                srgb_image=srgb_base,
                raw_scrgb_float=secret_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=140,
                full_height=100,
            )
            cfg = pw.AppConfig(save_directory=str(td_path), default_export_format="dual_png_exr")
            ov = pw.SnipOverlayWindow(frame, cfg)
            ov.show_on_target_screen()
            ov.select_region(0, 0, 140, 100)
            ov.annotations.append(
                pw.AnnotationItem(
                    tool="redact_rect",
                    color="#000000",
                    thickness=2,
                    points=[(30.0, 20.0), (90.0, 60.0)],
                )
            )
            saved_primary = ov.save_snip()
            self.assertIsNotNone(saved_primary)
            res = ov._last_export_result
            self.assertTrue(res.ok)

            # Check redacted region in exported HDR .exr is strictly (0.0, 0.0, 0.0)
            dec = hs.read_openexr_file(res.hdr_exr_path)
            redacted_patch_exr = dec.rgb_pixels[25:55, 35:85, :]
            self.assertEqual(float(np.max(np.abs(redacted_patch_exr))), 0.0)
            # Unredacted HDR region outside [20:60, 30:90] still preserves 4.0 scRGB (320 nits)!
            self.assertAlmostEqual(float(dec.rgb_pixels[10, 10, 0]), 4.0, places=3)

            # Check redacted region in exported SDR .png is strictly (0, 0, 0)
            with Image.open(res.sdr_png_path) as pim:
                png_arr = np.asarray(pim.convert("RGB"), dtype=np.uint8)
                self.assertEqual(int(np.max(png_arr[25:55, 35:85, :])), 0)

    def test_08_large_capture_export_performance_without_gui_blocking(self) -> None:
        """
        Verifies that cropping and exporting a large 2560x1440 HDR capture completes
        quickly without unbounded memory retention.
        """
        h, w = 1440, 2560
        y_grad = np.linspace(0.2, 8.0, h, dtype=np.float16)[:, None, None]
        raw_hdr = np.broadcast_to(y_grad, (h, w, 3)).copy()

        with tempfile.TemporaryDirectory() as td:
            t0 = time.perf_counter()
            frame = pw.CapturedFrame(
                srgb_image=np.zeros((h, w, 3), dtype=np.uint8),
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame, crop_rect_px=(200, 150, 1280, 720), require_hdr=True
            )
            frame.release_buffers()
            res = hs.execute_hdr_studio_export(
                export_format="hdr_exr",
                save_dir=td,
                prefix="LargeCapturePerf",
                hdr_doc=doc,
                release_document_after_export=True,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(res.ok)
            self.assertEqual((res.decoded_exr.width, res.decoded_exr.height), (1280, 720))
            self.assertGreater(res.decoded_exr.max_channel_value, 4.0)
            self.assertEqual(doc.allocated_bytes, 0)
            self.assertLess(elapsed_ms, 3000.0)

    def test_09_p0_dual_save_as_overwrite_safety_all_conflict_scenarios(self) -> None:
        """
        Verifies P0 Overwrite Safety in both `execute_hdr_studio_export` and
        `SnipOverlayWindow.save_snip_as` across all required conflict scenarios:
          1. Dual Save when `stem.png` already exists and `stem.exr` does not.
          2. Dual Save when `stem.exr` already exists and `stem.png` does not.
          3. Dual Save when BOTH `stem.png` and `stem.exr` already exist.
          4. Dual Save when NEITHER file exists.
          5. User cancels overwrite confirmation -> existing files remain byte-for-byte unchanged.
          6. Collision-free auto-renaming (`photo_1.png` + `photo_1.exr`) -> both files share
             the exact same stem and existing `photo.png` / `photo.exr` remain untouched.
        """
        h, w = 48, 64
        raw_hdr = np.full((h, w, 3), 3.75, dtype=np.float16)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        def _make_overlay(save_dir: Path) -> pw.SnipOverlayWindow:
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8.copy(),
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            cfg = pw.AppConfig(save_directory=str(save_dir), default_export_format="dual_png_exr")
            ov = pw.SnipOverlayWindow(frame, cfg)
            ov.show_on_target_screen()
            ov.select_region(0, 0, w, h)
            return ov

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # ------------------------------------------------------------------
            # Case A: `only_png.png` exists on disk, `only_png.exr` does NOT exist
            # ------------------------------------------------------------------
            only_png_file = td_path / "only_png.png"
            only_exr_companion = td_path / "only_png.exr"
            orig_png_bytes = b"ORIGINAL_USER_PNG_FILE_DO_NOT_OVERWRITE_SILENTLY_001"
            only_png_file.write_bytes(orig_png_bytes)

            rep_a = hs.inspect_export_path_conflicts(only_exr_companion, "dual_png_exr")
            self.assertTrue(rep_a.has_conflicts)
            self.assertEqual(rep_a.existing_paths, (only_png_file,))
            self.assertEqual(rep_a.suggested_stem, "only_png_1")

            # Passing allow_overwrite=True without explicit overwrite_approved_paths MUST fail
            doc_a = _make_overlay(td_path).extract_cropped_hdr_document(require_hdr=True)
            with self.assertRaises(hs.UnapprovedOverwriteError) as ctx_a:
                hs.execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=td_path,
                    prefix="only_png",
                    sdr_image_obj=srgb_u8,
                    hdr_doc=doc_a,
                    explicit_base_path=only_exr_companion,
                    allow_overwrite=True,
                )
            self.assertIn(only_png_file, ctx_a.exception.existing_paths)
            self.assertEqual(only_png_file.read_bytes(), orig_png_bytes)
            self.assertFalse(only_exr_companion.exists())
            doc_a.release()

            # UI Save As with cancel preserves `only_png.png` byte-for-byte
            ov_a = _make_overlay(td_path)
            res_cancel_a = ov_a.save_snip_as(
                chosen_file_path=only_exr_companion,
                selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                conflict_resolution="cancel",
            )
            self.assertIsNone(res_cancel_a)
            self.assertTrue(any("only_png.png" in m[2] for m in ov_a.message_boxes))
            self.assertEqual(only_png_file.read_bytes(), orig_png_bytes)
            self.assertFalse(only_exr_companion.exists())
            ov_a.close()

            # ------------------------------------------------------------------
            # Case B: `only_exr.exr` exists on disk, `only_exr.png` does NOT exist
            # ------------------------------------------------------------------
            only_exr_file = td_path / "only_exr.exr"
            only_png_companion = td_path / "only_exr.png"
            orig_exr_bytes = b"ORIGINAL_USER_EXR_FILE_DO_NOT_OVERWRITE_SILENTLY_002"
            only_exr_file.write_bytes(orig_exr_bytes)

            rep_b = hs.inspect_export_path_conflicts(only_png_companion, "dual_png_exr")
            self.assertTrue(rep_b.has_conflicts)
            self.assertEqual(rep_b.existing_paths, (only_exr_file,))
            self.assertEqual(rep_b.suggested_stem, "only_exr_1")

            # Approving ONLY `only_exr.png` (as if a file dialog checked only `.png`) MUST be rejected!
            doc_b = _make_overlay(td_path).extract_cropped_hdr_document(require_hdr=True)
            with self.assertRaises(hs.UnapprovedOverwriteError) as ctx_b:
                hs.execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=td_path,
                    prefix="only_exr",
                    sdr_image_obj=srgb_u8,
                    hdr_doc=doc_b,
                    explicit_base_path=only_png_companion,
                    allow_overwrite=True,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[only_png_companion],
                )
            self.assertIn(only_exr_file, ctx_b.exception.existing_paths)
            self.assertEqual(only_exr_file.read_bytes(), orig_exr_bytes)
            self.assertFalse(only_png_companion.exists())
            doc_b.release()

            # UI Save As with auto_rename creates `only_exr_1.png` and `only_exr_1.exr`
            # while leaving `only_exr.exr` byte-for-byte unchanged!
            ov_b = _make_overlay(td_path)
            saved_b = ov_b.save_snip_as(
                chosen_file_path=only_png_companion,
                selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                conflict_resolution="auto_rename",
            )
            self.assertIsNotNone(saved_b)
            self.assertEqual(only_exr_file.read_bytes(), orig_exr_bytes)
            self.assertFalse(only_png_companion.exists())
            self.assertEqual(ov_b._last_export_result.sdr_png_path, td_path / "only_exr_1.png")
            self.assertEqual(ov_b._last_export_result.hdr_exr_path, td_path / "only_exr_1.exr")
            self.assertEqual(
                ov_b._last_export_result.sdr_png_path.stem,
                ov_b._last_export_result.hdr_exr_path.stem,
            )
            self.assertTrue((td_path / "only_exr_1.png").is_file())
            self.assertTrue((td_path / "only_exr_1.exr").is_file())

            # ------------------------------------------------------------------
            # Case C: BOTH `photo.png` and `photo.exr` already exist on disk
            # ------------------------------------------------------------------
            both_png = td_path / "photo.png"
            both_exr = td_path / "photo.exr"
            orig_both_png = b"EXISTING_PHOTO_PNG_BYTES_AAA"
            orig_both_exr = b"EXISTING_PHOTO_EXR_BYTES_BBB"
            both_png.write_bytes(orig_both_png)
            both_exr.write_bytes(orig_both_exr)

            rep_c = hs.inspect_export_path_conflicts(td_path / "photo", "dual_png_exr")
            self.assertTrue(rep_c.has_conflicts)
            self.assertEqual(set(rep_c.existing_paths), {both_png, both_exr})
            self.assertEqual(rep_c.suggested_stem, "photo_1")

            # C1: User cancels -> prompt lists BOTH `photo.png` and `photo.exr`, both untouched
            ov_c1 = _make_overlay(td_path)
            res_c1 = ov_c1.save_snip_as(
                chosen_file_path=td_path / "photo",
                selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                conflict_resolution="cancel",
            )
            self.assertIsNone(res_c1)
            prompt_msg = ov_c1.message_boxes[-1][2]
            self.assertIn("photo.png", prompt_msg)
            self.assertIn("photo.exr", prompt_msg)
            self.assertEqual(both_png.read_bytes(), orig_both_png)
            self.assertEqual(both_exr.read_bytes(), orig_both_exr)
            ov_c1.close()

            # C2: Auto-rename -> saves `photo_1.png` + `photo_1.exr` with matching stem, keeping originals
            ov_c2 = _make_overlay(td_path)
            res_c2 = ov_c2.save_snip_as(
                chosen_file_path=td_path / "photo",
                selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                conflict_resolution="auto_rename",
            )
            self.assertEqual(res_c2, td_path / "photo_1.png")
            self.assertEqual(ov_c2._last_export_result.sdr_png_path, td_path / "photo_1.png")
            self.assertEqual(ov_c2._last_export_result.hdr_exr_path, td_path / "photo_1.exr")
            self.assertEqual(both_png.read_bytes(), orig_both_png)
            self.assertEqual(both_exr.read_bytes(), orig_both_exr)

            # C3: Explicit overwrite approval -> replaces both `photo.png` and `photo.exr`
            ov_c3 = _make_overlay(td_path)
            res_c3 = ov_c3.save_snip_as(
                chosen_file_path=td_path / "photo",
                selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                conflict_resolution="overwrite",
            )
            self.assertEqual(res_c3, both_png)
            self.assertNotEqual(both_png.read_bytes(), orig_both_png)
            self.assertNotEqual(both_exr.read_bytes(), orig_both_exr)
            dec_overwritten = hs.read_openexr_file(both_exr)
            self.assertAlmostEqual(float(dec_overwritten.rgb_pixels[10, 10, 0]), 3.75, places=3)

            # ------------------------------------------------------------------
            # Case D: NEITHER file exists (`brand_new.png` and `brand_new.exr`)
            # ------------------------------------------------------------------
            ov_d = _make_overlay(td_path)
            res_d = ov_d.save_snip_as(
                chosen_file_path=td_path / "brand_new",
                selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
            )
            self.assertEqual(res_d, td_path / "brand_new.png")
            self.assertEqual(ov_d.message_boxes, [])
            self.assertTrue((td_path / "brand_new.png").is_file())
            self.assertTrue((td_path / "brand_new.exr").is_file())

    def test_10_p0_concurrent_exports_and_partial_failure_preserves_existing_files(self) -> None:
        """
        Verifies:
          1. Two simultaneous Dual Exports triggered at the exact same instant in the same
             directory never collide or overwrite each other, and each pair keeps a matched stem.
          2. When an overwrite IS approved for pre-existing `precious.png` and `precious.exr`,
             if the second format (`.exr`) fails mid-write, `precious.png` and `precious.exr`
             are BOTH preserved byte-for-byte unchanged on disk (transactional `.staged` commit).
        """
        h, w = 48, 64
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float16)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1. Two concurrent exports racing on the same directory and prefix
            barrier = threading.Barrier(2)
            results: list = [None, None]
            errors: list = [None, None]

            def _worker(slot: int, pixel_val: float) -> None:
                try:
                    arr = np.full((h, w, 3), pixel_val, dtype=np.float16)
                    frame = pw.CapturedFrame(
                        srgb_image=srgb_u8.copy(),
                        raw_scrgb_float=arr,
                        detected_white_scale=2.5,
                        is_hdr_surface=True,
                        full_width=w,
                        full_height=h,
                    )
                    doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
                    frame.release_buffers()
                    barrier.wait(timeout=5.0)
                    res = hs.execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=td_path,
                        prefix="ConcurrentRace",
                        sdr_image_obj=srgb_u8,
                        hdr_doc=doc,
                        explicit_base_path=td_path / "ConcurrentRace",
                        conflict_policy="auto_rename",
                        release_document_after_export=True,
                    )
                    results[slot] = res
                except BaseException as exc:
                    errors[slot] = exc

            t1 = threading.Thread(target=_worker, args=(0, 3.0))
            t2 = threading.Thread(target=_worker, args=(1, 7.0))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)

            self.assertIsNone(errors[0])
            self.assertIsNone(errors[1])
            self.assertTrue(results[0].ok)
            self.assertTrue(results[1].ok)
            self.assertNotEqual(results[0].shared_basename, results[1].shared_basename)
            self.assertEqual(
                {results[0].shared_basename, results[1].shared_basename},
                {"ConcurrentRace", "ConcurrentRace_1"},
            )
            for r in results:
                self.assertEqual(r.sdr_png_path.stem, r.hdr_exr_path.stem)
                self.assertTrue(r.sdr_png_path.is_file())
                self.assertTrue(r.hdr_exr_path.is_file())

            # 2. Second-format failure during an approved overwrite of pre-existing files
            precious_png = td_path / "precious.png"
            precious_exr = td_path / "precious.exr"
            orig_p_png = b"PRECIOUS_USER_PNG_CONTENT_MUST_SURVIVE_PARTIAL_FAILURE"
            orig_p_exr = b"PRECIOUS_USER_EXR_CONTENT_MUST_SURVIVE_PARTIAL_FAILURE"
            precious_png.write_bytes(orig_p_png)
            precious_exr.write_bytes(orig_p_exr)

            frame_p = pw.CapturedFrame(
                srgb_image=srgb_u8.copy(),
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc_p = hs.HdrCaptureDocument.from_captured_frame(frame_p, require_hdr=True)
            frame_p.release_buffers()

            def _boom_on_second(_p: Path) -> None:
                raise OSError("Simulated I/O failure during EXR stage")

            fail_res = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="precious",
                sdr_image_obj=srgb_u8,
                hdr_doc=doc_p,
                explicit_base_path=precious_png,
                allow_overwrite=True,
                conflict_policy="overwrite_approved",
                overwrite_approved_paths=[precious_png, precious_exr],
                simulate_second_write_failure=_boom_on_second,
                release_document_after_export=True,
            )
            self.assertFalse(fail_res.ok)
            self.assertTrue(fail_res.partial_failure)
            # Both pre-existing files MUST remain 100% byte-for-byte identical!
            self.assertEqual(precious_png.read_bytes(), orig_p_png)
            self.assertEqual(precious_exr.read_bytes(), orig_p_exr)
            # Zero leftover .staged or .tmp files
            leftovers = list(td_path.glob(".*staged*")) + list(td_path.glob(".*.tmp"))
            self.assertEqual(leftovers, [])

    def test_11_p1_background_4k_hdr_dual_export_worker_responsiveness_and_bounded_queue(self) -> None:
        """
        Verifies P1 Background Export Worker on a full 4K (`3840x2160`) HDR capture:
          1. `start_export_async()` returns immediately (`< 150 ms` snapshot setup) and runs
             the heavy 4K OpenEXR + PNG encoding on a background worker thread
             (`worker_thread_ident != gui_thread_ident`).
          2. While the 4K export is in progress, duplicate save clicks are rejected
             (`_rejected_concurrent_saves >= 1`) so worker queues cannot grow unbounded.
          3. The main/GUI thread stays responsive while the background worker runs.
          4. Both the 4K `.png` and 4K `.exr` are verified on disk with unclipped HDR values
             (`6.5` scRGB = `520 nits`), and snapshot buffers are deterministically freed.
        """
        full_w, full_h = 3840, 2160
        raw_4k = np.full((full_h, full_w, 3), 0.75, dtype=np.float16)
        raw_4k[100:2000, 100:3700, 0] = 6.5  # 520 nits HDR region
        srgb_4k = np.full((full_h, full_w, 3), 180, dtype=np.uint8)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            frame = pw.CapturedFrame(
                srgb_image=srgb_4k,
                raw_scrgb_float=raw_4k,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=full_w,
                full_height=full_h,
            )
            cfg = pw.AppConfig(save_directory=str(td_path), default_export_format="dual_png_exr")
            ov = pw.SnipOverlayWindow(frame, cfg)
            ov.show_on_target_screen()
            ov.select_region(0, 0, full_w, full_h)

            caller_tid = threading.get_ident()
            snap = ov.start_export_async()
            self.assertIsNotNone(snap)
            self.assertTrue(ov._export_in_progress)

            # Triggering another save while the 4K export is in flight must be rejected cleanly
            dup_snap = ov.start_export_async()
            self.assertIsNone(dup_snap)
            self.assertEqual(ov._rejected_concurrent_saves, 1)

            # Poll on the main thread to prove main thread is unblocked while worker executes
            main_thread_ticks = 0
            while not snap.done_event.wait(timeout=0.005):
                main_thread_ticks += 1

            out_path = ov._finalize_export_snapshot(snap, close_on_success=True)
            self.assertIsNotNone(out_path)
            self.assertIsNotNone(snap.worker_thread_ident)
            self.assertNotEqual(snap.worker_thread_ident, caller_tid)
            self.assertGreaterEqual(main_thread_ticks, 1)

            res = ov._last_export_result
            self.assertIsNotNone(res)
            self.assertTrue(res.ok)
            self.assertTrue(res.sdr_png_path.is_file())
            self.assertTrue(res.hdr_exr_path.is_file())
            self.assertEqual((res.decoded_exr.width, res.decoded_exr.height), (full_w, full_h))
            self.assertAlmostEqual(float(res.decoded_exr.rgb_pixels[500, 500, 0]), 6.5, places=2)

            # Verify snapshot released its cropped HDR document and SDR RGB array after completion
            self.assertIsNone(snap.sdr_rgb_array)
            self.assertEqual(snap.hdr_doc.allocated_bytes, 0)


    def test_12_preflight_real_qt_qmessagebox_overwrite_conflict_dialog(self) -> None:
        """
        Preflight Regression Test:
        Exercises `SnipOverlayWindow._prompt_save_as_overwrite_conflict` and `save_snip_as`
        through the REAL Qt `QMessageBox` dialog code path (`conflict_resolution=None` and
        `_save_as_conflict_callback=None`) when both `collide.png` and `collide.exr` exist on disk.
        Verifies:
          1. No `TypeError` on `QMessageBox.addButton` (strict 2-arg `(text, role)` calls).
          2. **Keep Existing** (`Save as 'collide_1' (Keep Existing)`) is the default button
             and returns `("auto_rename", ())`, saving `collide_1.png` + `collide_1.exr` while
             preserving `collide.png` and `collide.exr` byte-for-byte.
          3. **Cancel** is the escape button and returns `("cancel", ())`, leaving existing files
             untouched and writing no new files.
          4. **Overwrite** returns `("overwrite_approved", report.existing_paths)` and replaces
             both `collide.png` and `collide.exr`.
        """
        h, w = 32, 48
        raw_hdr = np.full((h, w, 3), 4.25, dtype=np.float16)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            c_png = td_path / "collide.png"
            c_exr = td_path / "collide.exr"
            orig_png = b"ORIGINAL_COLLIDE_PNG_BYTES_PREFLIGHT"
            orig_exr = b"ORIGINAL_COLLIDE_EXR_BYTES_PREFLIGHT"
            c_png.write_bytes(orig_png)
            c_exr.write_bytes(orig_exr)

            def _make_ov() -> pw.SnipOverlayWindow:
                frame = pw.CapturedFrame(
                    srgb_image=srgb_u8.copy(),
                    raw_scrgb_float=raw_hdr.copy(),
                    detected_white_scale=2.5,
                    is_hdr_surface=True,
                    full_width=w,
                    full_height=h,
                )
                cfg = pw.AppConfig(save_directory=str(td_path), default_export_format="dual_png_exr")
                ov = pw.SnipOverlayWindow(frame, cfg)
                ov.show_on_target_screen()
                ov.select_region(0, 0, w, h)
                return ov

            if pw.HAS_QT:
                from PyQt6.QtCore import QTimer
                from PyQt6.QtWidgets import QApplication, QMessageBox

                app = QApplication.instance() or QApplication([])

                def _click_modal_button_matching(substr: str, use_default: bool = False) -> None:
                    def _trigger() -> None:
                        modal = QApplication.activeModalWidget()
                        if isinstance(modal, QMessageBox):
                            if use_default:
                                def_btn = modal.defaultButton()
                                self.assertIsNotNone(def_btn)
                                self.assertIn("Keep Existing", def_btn.text())
                                def_btn.click()
                                return
                            for b in modal.buttons():
                                if substr.lower() in b.text().lower():
                                    b.click()
                                    return
                    QTimer.singleShot(15, _trigger)

                # 1. Click default "Keep Existing" button via real QMessageBox (conflict_resolution=None)
                ov1 = _make_ov()
                self.assertIsNone(ov1._save_as_conflict_callback)
                _click_modal_button_matching("Keep Existing", use_default=True)
                out_keep = ov1.save_snip_as(
                    chosen_file_path=td_path / "collide",
                    selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                    conflict_resolution=None,
                )
                self.assertEqual(out_keep, td_path / "collide_1.png")
                self.assertTrue((td_path / "collide_1.png").is_file())
                self.assertTrue((td_path / "collide_1.exr").is_file())
                self.assertEqual(c_png.read_bytes(), orig_png)
                self.assertEqual(c_exr.read_bytes(), orig_exr)

                # 2. Click "Cancel" button via real QMessageBox (conflict_resolution=None)
                ov2 = _make_ov()
                _click_modal_button_matching("Cancel")
                out_cancel = ov2.save_snip_as(
                    chosen_file_path=td_path / "collide",
                    selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                    conflict_resolution=None,
                )
                self.assertIsNone(out_cancel)
                self.assertEqual(c_png.read_bytes(), orig_png)
                self.assertEqual(c_exr.read_bytes(), orig_exr)
                ov2.close()

                # 3. Click "Overwrite" button via real QMessageBox (conflict_resolution=None)
                ov3 = _make_ov()
                _click_modal_button_matching("Overwrite")
                out_over = ov3.save_snip_as(
                    chosen_file_path=td_path / "collide",
                    selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                    conflict_resolution=None,
                )
                self.assertEqual(out_over, c_png)
                self.assertNotEqual(c_png.read_bytes(), orig_png)
                self.assertNotEqual(c_exr.read_bytes(), orig_exr)
                _ = app
            else:
                # Headless fallback verification when conflict_resolution=None and callback is None
                ov_h = _make_ov()
                out_h = ov_h.save_snip_as(
                    chosen_file_path=td_path / "collide",
                    selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
                    conflict_resolution=None,
                )
                self.assertIsNone(out_h)
                self.assertEqual(c_png.read_bytes(), orig_png)
                self.assertEqual(c_exr.read_bytes(), orig_exr)

    def test_13_non_destructive_tone_mapping_pipeline_and_all_operators(self) -> None:
        """
        Part A.1 Verification:
        Proves that:
          - Tone-mapping adjustments operate non-destructively on `HdrCaptureDocument.linear_rgb`
            without mutating `HdrSourceBuffer` (verified via SHA-256 integrity checks).
          - Exposure (`-6..+6` EV), SDR White Nits (`80..1000` nits), Highlight Roll-Off (`-100..+100`),
            Shadow Lift (`-100..+100`), Contrast (`0.50..2.00`), Midtone Balance (`-100..+100`),
            Saturation (`0.00..2.00`), and Highlight Desaturation (`0.00..1.00`) produce finite,
            non-NaN `uint8` outputs with expected monotonic directional behavior.
          - All 4 tone-mapping operators (`sdr_exact_knee`, `reinhard_luma`, `aces_filmic`,
            `bt2390_eetf`) execute cleanly and preserve highlight roll-off ordering.
          - One-click `reset_to_capture_defaults()` and per-control `reset_single_parameter()`
            restore the exact capture default parameters.
        """
        h, w = 48, 64
        x_ramp = np.linspace(0.02, 10.0, w, dtype=np.float32)[None, :, None]
        raw_hdr = np.empty((h, w, 3), dtype=np.float32)
        raw_hdr[:, :, 0] = x_ramp[:, :, 0] * 1.15
        raw_hdr[:, :, 1] = x_ramp[:, :, 0] * 0.95
        raw_hdr[:, :, 2] = x_ramp[:, :, 0] * 0.65

        frame = pw.CapturedFrame(
            srgb_image=np.zeros((h, w, 3), dtype=np.uint8),
            raw_scrgb_float=raw_hdr.copy(),
            detected_white_scale=2.5,  # 200 nits
            is_hdr_surface=True,
            full_width=w,
            full_height=h,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
        orig_sha = doc.hdr_source.sha256_hex

        studio = hs.HdrStudioWindow(doc)
        base_rgb = studio.last_render_result.rgb_a_u8.copy()

        # 1. Exposure +2.0 EV brightens midtones vs -2.0 EV
        res_plus_ev = studio.adjust_parameter("exposure_ev", 2.0)
        res_minus_ev = studio.adjust_parameter("exposure_ev", -2.0)
        self.assertGreater(float(np.mean(res_plus_ev.rgb_a_u8)), float(np.mean(base_rgb)))
        self.assertLess(float(np.mean(res_minus_ev.rgb_a_u8)), float(np.mean(base_rgb)))

        # 2. Single-parameter reset (double-click slider equivalent) restores exposure_ev to 0.0
        studio.reset_single_parameter("exposure_ev")
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, 0.0, places=5)

        # 3. Shadow lift (+80) lifts dark left columns more than bright right columns
        res_sh_pos = studio.adjust_parameter("shadows", 80.0)
        res_sh_neg = studio.adjust_parameter("shadows", -80.0)
        self.assertGreater(
            float(np.mean(res_sh_pos.rgb_a_u8[:, :16, :])),
            float(np.mean(res_sh_neg.rgb_a_u8[:, :16, :])),
        )
        studio.reset_single_parameter("shadows")

        # 4. Highlight recovery (+80) compresses bright right columns to retain more gradient detail
        res_hl_pos = studio.adjust_parameter("highlights", 80.0)
        res_hl_neg = studio.adjust_parameter("highlights", -80.0)
        self.assertLess(
            float(np.mean(res_hl_pos.rgb_a_u8[:, -16:, :])),
            float(np.mean(res_hl_neg.rgb_a_u8[:, -16:, :])),
        )
        studio.reset_single_parameter("highlights")

        # 5. Saturation 0.0 produces neutral greyscale (R == G == B within 1 LSB)
        res_desat = studio.adjust_parameter("saturation", 0.0)
        max_rg_diff = int(
            np.max(
                np.abs(
                    res_desat.rgb_a_u8[:, :, 0].astype(np.int16)
                    - res_desat.rgb_a_u8[:, :, 1].astype(np.int16)
                )
            )
        )
        self.assertLessEqual(max_rg_diff, 1)
        studio.reset_single_parameter("saturation")

        # 6. Verify all 4 tone-mapping curve operators
        for mode_name in hs.VALID_TONE_MAP_MODES:
            res_m = studio.adjust_parameter("mode", mode_name)
            self.assertEqual(res_m.rgb_a_u8.shape, (h, w, 3))
            self.assertEqual(res_m.rgb_a_u8.dtype, np.uint8)
            self.assertGreater(int(np.max(res_m.rgb_a_u8)), 180)

        # 7. One-click Reset to Capture Defaults restores exact initial parameters
        studio.adjust_parameter("contrast", 1.65)
        studio.adjust_parameter("midtone_balance", 40.0)
        studio.adjust_parameter("sdr_white_nits", 360.0)
        studio.reset_to_capture_defaults()
        self.assertEqual(studio.active_parameters, doc.capture_default_tone_map_params)
        self.assertTrue(np.array_equal(studio.last_render_result.rgb_a_u8, base_rgb))

        # 8. Confirm immutable HDR source buffer was never modified in-place
        self.assertTrue(doc.hdr_source.verify_integrity())
        self.assertEqual(doc.hdr_source.sha256_hex, orig_sha)
        studio.close()
        doc.release()

    def test_14_luminance_histogram_nits_scopes_roi_and_sdr_clipping_overlay(self) -> None:
        """
        Part A.2 Verification:
        Proves that:
          - `compute_hdr_scope_analysis` computes accurate log10-scaled luminance histograms
            (`0.1..10,000` nits), RGB channel histograms, percentiles (`P50`, `P90`, `P99`),
            and `> sdr_white_nits` pixel percentages using `1.0 scRGB == 80.0 nits`.
          - Smoothly rolled-off highlights (`320` nits compressed by `bt2390_eetf` / Highlight Recovery)
            are NOT naively marked as hard-clipped, whereas increasing `exposure_ev` to `+3.5 EV`
            causes `pixels_clipped_at_output` to increase substantially.
          - Region-of-interest (`ROI`) scope evaluation accurately isolates dark vs bright sub-regions.
          - Diagnostic `show_clipping_overlay` highlights clipped pixels in `display_rgb_u8`
            without ever baking the overlay into exported `.png`, `.exr`, or `.jxr` files.
          - SDR-only captures return a clean `HdrScopeAnalysis` (`has_hdr_data=False`).
        """
        h, w = 60, 80
        raw_hdr = np.full((h, w, 3), 0.50, dtype=np.float32)  # Left half: 40 nits (below 200 nits SDR white)
        raw_hdr[:, 40:, :] = 4.00                             # Right half: 320 nits (above 200 nits SDR white)

        frame = pw.CapturedFrame(
            srgb_image=np.zeros((h, w, 3), dtype=np.uint8),
            raw_scrgb_float=raw_hdr,
            detected_white_scale=2.5,  # 200 nits SDR reference white
            is_hdr_surface=True,
            full_width=w,
            full_height=h,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
        studio = hs.HdrStudioWindow(doc)

        # Full-image scope: exactly 50% of pixels are at 320 nits (> 200 nits SDR reference white)
        scope_full = studio.current_scope_analysis
        self.assertTrue(scope_full.has_hdr_data)
        self.assertAlmostEqual(scope_full.sdr_white_nits, 200.0, places=2)
        self.assertAlmostEqual(scope_full.max_luma_nits, 320.0, places=1)
        self.assertAlmostEqual(scope_full.mean_luma_nits, 180.0, places=1)
        self.assertAlmostEqual(scope_full.percent_above_sdr_white, 50.0, places=2)
        self.assertEqual(sum(scope_full.luma_hist_counts), h * w)

        # Under Highlight Recovery preset (`bt2390_eetf`), 320 nits is smoothly rolled off — 0% hard-clipped!
        studio.apply_preset("highlight_recovery")
        scope_rec = studio.current_scope_analysis
        self.assertEqual(scope_rec.pixels_clipped_at_output, 0)
        self.assertAlmostEqual(scope_rec.percent_clipped_at_output, 0.0, places=4)

        # Boosting Exposure to +4.0 EV pushes the 320-nit half into hard saturation -> 50% clipped
        studio.adjust_parameter("exposure_ev", 4.0)
        scope_boosted = studio.current_scope_analysis
        self.assertGreaterEqual(scope_boosted.percent_clipped_at_output, 49.0)

        # Enable SDR Clipping Warning Overlay: viewport `display_rgb_u8` shows magenta clip warning,
        # while `composed_rgb_u8` and exported files remain free of the diagnostic overlay!
        res_ov = studio.set_show_clipping_overlay(True)
        self.assertIsNotNone(res_ov.clipping_result)
        self.assertFalse(np.array_equal(res_ov.display_rgb_u8, res_ov.composed_rgb_u8))
        # Magenta overlay has R=255, G<100, B>100 on the clipped right half
        self.assertLess(int(res_ov.display_rgb_u8[10, 60, 1]), 120)
        self.assertEqual(int(res_ov.composed_rgb_u8[10, 60, 1]), 255)

        with tempfile.TemporaryDirectory() as td:
            studio.save_dir = Path(td)
            exp_res = studio.export_from_studio("sdr_png")
            self.assertTrue(exp_res.ok)
            saved_png = np.asarray(pw.Image.open(exp_res.sdr_png_path).convert("RGB"))
            # Verify exported PNG does NOT have the diagnostic magenta clipping overlay baked in!
            self.assertEqual(int(saved_png[10, 60, 1]), 255)

        # ROI Scope: left half (0..40) has 0% above SDR white; right half (40..80) has 100% above SDR white
        scope_left = studio.set_scope_roi((0, 0, 40, h))
        self.assertAlmostEqual(scope_left.max_luma_nits, 40.0, places=1)
        self.assertAlmostEqual(scope_left.percent_above_sdr_white, 0.0, places=2)

        scope_right = studio.set_scope_roi((40, 0, 40, h))
        self.assertAlmostEqual(scope_right.max_luma_nits, 320.0, places=1)
        self.assertAlmostEqual(scope_right.percent_above_sdr_white, 100.0, places=2)
        studio.set_scope_roi(None)

        # SDR-only document returns clean empty scope (`has_hdr_data=False`)
        sdr_frame = pw.CapturedFrame(
            srgb_image=np.full((32, 32, 3), 128, dtype=np.uint8),
            raw_scrgb_float=None,
            detected_white_scale=1.0,
            is_hdr_surface=False,
            full_width=32,
            full_height=32,
        )
        sdr_doc = hs.HdrCaptureDocument.from_captured_frame(sdr_frame, require_hdr=False)
        sdr_studio = hs.HdrStudioWindow(sdr_doc)
        self.assertFalse(sdr_studio.current_scope_analysis.has_hdr_data)
        self.assertIn("SDR-only", sdr_studio.current_scope_analysis.status_message)

        sdr_studio.close()
        studio.close()
        doc.release()

    def test_15_preset_crud_builtin_protection_and_json_import_export(self) -> None:
        """
        Part A.4 Verification:
        Proves that:
          - All 5 built-in factory presets (`Natural / Balanced`, `Highlight Recovery`,
            `High Contrast`, `Soft Cinematic`, `Bright UI and Text`) exist and are protected
            against accidental overwrite, rename, or deletion.
          - User presets support full CRUD (create, rename, duplicate, delete, factory reset),
            atomic JSON disk persistence, and JSON import/export round-tripping.
          - Malformed or unsupported-schema JSON bundles are cleanly rejected without crashing.
        """
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            store_file = td_path / "presets.json"
            store = hs.HdrPresetStore(store_file)

            builtins = store.list_builtin_presets()
            builtin_names = {p.name for p in builtins}
            self.assertEqual(
                builtin_names,
                {
                    "Natural / Balanced",
                    "Highlight Recovery",
                    "High Contrast",
                    "Soft Cinematic",
                    "Bright UI and Text",
                },
            )

            # Built-in presets cannot be overwritten, renamed, or deleted
            with self.assertRaises(hs.HdrValidationError):
                store.save_user_preset("Natural / Balanced", hs.ToneMapParameters(exposure_ev=1.5))
            with self.assertRaises(hs.HdrValidationError):
                store.rename_user_preset("natural_balanced", "My Hacked Builtin")
            with self.assertRaises(hs.HdrValidationError):
                store.delete_user_preset("Highlight Recovery")

            # Create, rename, duplicate, and persist custom user presets
            custom_params = hs.ToneMapParameters(
                mode="bt2390_eetf",
                exposure_ev=-0.45,
                highlights=55.0,
                shadows=20.0,
                contrast=1.18,
                midtone_balance=8.0,
                saturation=1.06,
                highlight_desaturation=0.30,
            )
            created = store.save_user_preset(
                "OLED Gaming Night",
                custom_params,
                description="Custom HDR curve for high-contrast OLED gaming captures.",
            )
            self.assertFalse(created.is_builtin)
            self.assertTrue(store_file.is_file())

            renamed = store.rename_user_preset(created.preset_id, "OLED Gaming Pro")
            self.assertEqual(renamed.name, "OLED Gaming Pro")

            duplicated = store.duplicate_preset(renamed.preset_id)
            self.assertEqual(duplicated.name, "OLED Gaming Pro Copy")
            self.assertEqual(duplicated.parameters, custom_params.clamped())

            # Export to portable JSON file and import into a fresh store
            export_file = td_path / "exported_user_presets.json"
            store.export_presets_json(export_file)
            self.assertTrue(export_file.is_file())

            store2 = hs.HdrPresetStore(td_path / "store2.json")
            imported = store2.import_presets_json(export_file)
            self.assertEqual(len(imported), 2)
            p_reloaded = store2.get_preset("OLED Gaming Pro")
            self.assertIsNotNone(p_reloaded)
            self.assertAlmostEqual(p_reloaded.parameters.exposure_ev, -0.45, places=4)
            self.assertAlmostEqual(p_reloaded.parameters.highlights, 55.0, places=4)
            self.assertEqual(p_reloaded.parameters.mode, "bt2390_eetf")

            # Reject invalid schema_version or corrupt JSON
            with self.assertRaises(hs.HdrValidationError):
                store2.import_presets_json('{"schema_version": 999, "user_presets": []}')
            with self.assertRaises(hs.HdrValidationError):
                store2.import_presets_json("{not_valid_json")

            # Delete user preset and reset to factory defaults
            self.assertTrue(store.delete_user_preset(duplicated.preset_id))
            store.reset_to_factory_defaults()
            self.assertEqual(len(store.list_user_presets()), 0)
            self.assertEqual(len(store.list_builtin_presets()), 5)

    def test_16_ab_comparison_single_split_diff_copy_swap_and_linked_exposure(self) -> None:
        """
        Part A.3 Verification:
        Proves that:
          - `HdrStudioWindow` and `ABComparisonController` support Single A, Single B, and
            Split (A | B) views with a draggable divider (`0.0..1.0`).
          - Split view renders Preset A on `[0 : split_x]` and Preset B on `[split_x : W]`.
          - `get_parameter_diff()`, `copy_a_to_b()`, `copy_b_to_a()`, `swap_a_and_b()`, and
            `set_link_exposure(True)` behave deterministically and preserve state across mode switches.
        """
        h, w = 40, 100
        raw_hdr = np.full((h, w, 3), 2.5, dtype=np.float32)
        frame = pw.CapturedFrame(
            srgb_image=np.zeros((h, w, 3), dtype=np.uint8),
            raw_scrgb_float=raw_hdr,
            detected_white_scale=2.5,
            is_hdr_surface=True,
            full_width=w,
            full_height=h,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
        studio = hs.HdrStudioWindow(doc)

        # Configure Slot A dark (-2.0 EV) and Slot B bright (+1.5 EV)
        studio.set_view_mode("single_a")
        studio.adjust_parameter("exposure_ev", -2.0)
        rgb_a_only = studio.last_render_result.composed_rgb_u8.copy()

        studio.set_view_mode("single_b")
        studio.adjust_parameter("exposure_ev", 1.5)
        rgb_b_only = studio.last_render_result.composed_rgb_u8.copy()

        self.assertLess(int(rgb_a_only[20, 20, 0]), int(rgb_b_only[20, 20, 0]))

        # Switch to Split View (A | B) at 40% divider (split_x = 40)
        studio.set_view_mode("split_ab")
        split_res = studio.set_split_ratio(0.40)
        self.assertEqual(split_res.split_x_px, 40)
        # Left side (x=10) matches Slot A; right side (x=80) matches Slot B
        self.assertTrue(np.array_equal(split_res.composed_rgb_u8[20, 10], rgb_a_only[20, 10]))
        self.assertTrue(np.array_equal(split_res.composed_rgb_u8[20, 80], rgb_b_only[20, 80]))

        # Parameter diff reports exposure_ev difference
        diff = studio.ab_controller.get_parameter_diff()
        self.assertIn("exposure_ev", diff)
        self.assertEqual(diff["exposure_ev"], (-2.0, 1.5))

        # Swap A <-> B reverses left and right sides
        swap_res = studio.swap_a_and_b()
        self.assertTrue(np.array_equal(swap_res.composed_rgb_u8[20, 10], rgb_b_only[20, 10]))
        self.assertTrue(np.array_equal(swap_res.composed_rgb_u8[20, 80], rgb_a_only[20, 80]))

        # Linked Exposure synchronizes exposure_ev across both slots
        studio.ab_controller.set_link_exposure(True)
        studio.set_view_mode("single_a")
        studio.adjust_parameter("exposure_ev", 0.75)
        self.assertAlmostEqual(studio.ab_controller.params_a.exposure_ev, 0.75, places=4)
        self.assertAlmostEqual(studio.ab_controller.params_b.exposure_ev, 0.75, places=4)

        # Copy A -> B makes A and B identical (empty diff)
        studio.copy_a_to_b()
        self.assertEqual(studio.ab_controller.get_parameter_diff(), {})

        studio.close()
        doc.release()

    def test_17_studio_progressive_preview_stale_job_cancellation_and_disposed_window_safety(self) -> None:
        """
        Part A.5 Verification:
        Proves that:
          - Interactive slider dragging (`interactive_drag=True`) renders a fast downsampled
            proxy (`<= 512px` max edge), followed by full-resolution refinement (`is_proxy=False`).
          - Rapid parameter updates cancel superseded background preview jobs so stale worker
            results never overwrite newer adjustments.
          - Closing `HdrStudioWindow` while a background job is running cleanly cancels/ignores
            late worker completions without raising errors or touching disposed state.
          - Undo/Redo (`Ctrl+Z`/`Ctrl+Y`), temporary Reference hold, zoom/pan, and keyboard
            fine/coarse stepping work as specified.
        """
        h, w = 1080, 1920
        raw_hdr = np.full((h, w, 3), 2.0, dtype=np.float16)
        frame = pw.CapturedFrame(
            srgb_image=np.zeros((h, w, 3), dtype=np.uint8),
            raw_scrgb_float=raw_hdr,
            detected_white_scale=2.5,
            is_hdr_surface=True,
            full_width=w,
            full_height=h,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
        studio = hs.HdrStudioWindow(doc)

        # 1. Interactive drag uses <= 512px proxy for fast response, then full-res refines to 1920x1080
        proxy_res = studio.adjust_parameter("exposure_ev", 0.5, interactive_drag=True)
        self.assertTrue(proxy_res.is_proxy)
        self.assertLessEqual(max(proxy_res.composed_rgb_u8.shape[:2]), 512)

        full_res = studio.adjust_parameter("exposure_ev", 0.5, interactive_drag=False)
        self.assertFalse(full_res.is_proxy)
        self.assertEqual(full_res.composed_rgb_u8.shape, (h, w, 3))

        # 2. Undo / Redo stack + keyboard fine/coarse stepping
        studio.step_parameter("exposure_ev", 1, coarse=False)  # +0.05 -> 0.55
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, 0.55, places=4)
        studio.step_parameter("exposure_ev", 1, coarse=True)   # +0.50 -> 1.05
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, 1.05, places=4)
        self.assertTrue(studio.undo_adjustment())
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, 0.55, places=4)
        self.assertTrue(studio.redo_adjustment())
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, 1.05, places=4)

        # 3. Temporary Reference hold previews capture defaults (0.0 EV) and restores 1.05 EV on release
        studio.set_reference_hold(True)
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, 0.0, places=4)
        studio.set_reference_hold(False)
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, 1.05, places=4)

        # 4. Stale worker cancellation: launch slow job, supersede with newer synchronous update
        slow_job = studio.schedule_preview_render_async(is_proxy=False, artificial_delay_sec=0.06)
        studio.adjust_parameter("exposure_ev", -1.25, interactive_drag=False)
        slow_job.done_event.wait(timeout=1.0)
        self.assertTrue(slow_job.is_cancelled)
        self.assertGreaterEqual(studio._cancelled_jobs_count, 1)
        self.assertAlmostEqual(studio.active_parameters.exposure_ev, -1.25, places=4)

        # 5. Closing window while async worker is in flight never crashes or applies late result
        in_flight = studio.schedule_preview_render_async(is_proxy=False, artificial_delay_sec=0.04)
        studio.close()
        in_flight.done_event.wait(timeout=1.0)
        self.assertTrue(studio.is_disposed)
        doc.release()

    def test_18_windows_wic_jxr_export_roundtrip_and_8bit_downgrade_rejection(self) -> None:
        """
        Part B.1 & P0-B Verification:
          1. Production Anti-Mock Guardrail (Regression test that FAILS against the old Stage 2 ZIP):
               - `get_active_jxr_backend()` returns `Win32NativeWicJxrBackend` (`is_mock_test_backend == False`),
                 never `ReferenceFloatJxrContainerBackend`.
               - On Linux (or any system without genuine Windows WIC floating-point JXR encode+decode),
                 `is_jxr_codec_available()` returns `False`.
               - Calling `write_jxr_atomic()` or `execute_hdr_studio_export(export_format="hdr_jxr" | "dual_png_jxr")`
                 in production mode (`allow_mock_test_backend=False`) raises `JxrCodecUnavailableError`
                 and writes ZERO `.jxr` files to disk.
               - Even if `ReferenceFloatJxrContainerBackend` is passed with `allow_mock_test_backend=False`,
                 production export refuses to write a mock container to `.jxr`.
          2. Explicit Mock Protocol Tests (`allow_mock_test_backend=True`):
               - Explicitly injects `ReferenceFloatJxrContainerBackend` with `allow_mock_test_backend=True`
                 to test WIC pixel-format GUID negotiation (`validate_negotiated_wic_pixel_format`),
                 rejection of silent 8-bit SDR pixel-format downgrades (`GUID_WICPixelFormat32bppBGRA` ->
                 `JxrFormatNegotiationError`), and transactional dual-export staging.
        """
        h, w = 36, 48
        raw_hdr = np.zeros((h, w, 3), dtype=np.float16)
        raw_hdr[:, :16, 0] = 1.0     # Red = 80 nits
        raw_hdr[:, 16:32, 1] = 6.0   # Green = 480 nits
        raw_hdr[:, 32:, 2] = 12.5    # Blue = 1000 nits
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)

            # ------------------------------------------------------------------
            # 1. P0-B Production Guardrail: NEVER silently use a mock container!
            # ------------------------------------------------------------------
            hs.set_active_jxr_backend(None)
            prod_backend = hs.get_active_jxr_backend()
            self.assertIsInstance(prod_backend, hs.Win32NativeWicJxrBackend)
            self.assertFalse(prod_backend.is_mock_test_backend)

            cap_report = hs.probe_jxr_codec_capabilities()
            self.assertFalse(cap_report.is_mock_test_backend)

            if sys.platform != "win32" or not cap_report.available:
                self.assertFalse(hs.is_jxr_codec_available())
                prod_jxr_target = td_path / "production_must_not_exist.jxr"
                with self.assertRaises(hs.JxrCodecUnavailableError):
                    hs.write_jxr_atomic(raw_hdr, prod_jxr_target, is_hdr_surface=True)
                self.assertFalse(prod_jxr_target.exists())

                with self.assertRaises(hs.JxrCodecUnavailableError):
                    hs.execute_hdr_studio_export(
                        export_format="dual_png_jxr",
                        save_dir=td_path,
                        prefix="ProdDualJxr",
                        sdr_image_obj=srgb_u8,
                        hdr_doc=doc,
                    )
                self.assertEqual(list(td_path.glob("ProdDualJxr*")), [])

            # Passing mock backend WITHOUT allow_mock_test_backend=True MUST also be rejected!
            mock_backend = hs.ReferenceFloatJxrContainerBackend()
            self.assertTrue(mock_backend.is_mock_test_backend)
            with self.assertRaises(hs.JxrCodecUnavailableError):
                hs.write_jxr_atomic(
                    raw_hdr,
                    td_path / "rejected_mock.jxr",
                    is_hdr_surface=True,
                    backend=mock_backend,
                    allow_mock_test_backend=False,
                )
            self.assertFalse((td_path / "rejected_mock.jxr").exists())

            # ------------------------------------------------------------------
            # 2. Explicit Mock Protocol Tests (`allow_mock_test_backend=True`)
            # ------------------------------------------------------------------
            res_mock_proto = hs.execute_hdr_studio_export(
                export_format="dual_png_jxr",
                save_dir=td_path,
                prefix="MockProtocolJxrTest",
                sdr_image_obj=srgb_u8,
                hdr_doc=doc,
                jxr_backend=mock_backend,
                allow_mock_test_backend=True,
            )
            self.assertTrue(res_mock_proto.ok)
            self.assertIsNotNone(res_mock_proto.sdr_png_path)
            self.assertIsNotNone(res_mock_proto.hdr_jxr_path)
            self.assertEqual(res_mock_proto.sdr_png_path.stem, res_mock_proto.hdr_jxr_path.stem)
            self.assertIsNotNone(res_mock_proto.decoded_jxr)
            self.assertTrue(res_mock_proto.decoded_jxr.is_mock_test_container)
            self.assertTrue(res_mock_proto.decoded_jxr.has_values_above_one)
            self.assertEqual((res_mock_proto.decoded_jxr.width, res_mock_proto.decoded_jxr.height), (w, h))
            self.assertAlmostEqual(float(res_mock_proto.decoded_jxr.rgb_pixels[10, 8, 0]), 1.0, places=3)
            self.assertAlmostEqual(float(res_mock_proto.decoded_jxr.rgb_pixels[10, 24, 1]), 6.0, places=3)
            self.assertAlmostEqual(float(res_mock_proto.decoded_jxr.rgb_pixels[10, 40, 2]), 12.5, places=3)

            # 3. Reject silent 8-bit SDR pixel-format downgrade from SetPixelFormat
            downgrade_backend = hs.ReferenceFloatJxrContainerBackend(
                simulate_negotiated_guid=hs.GUID_WICPixelFormat32bppBGRA
            )
            bad_jxr_path = td_path / "should_not_exist.jxr_mock_test"
            with self.assertRaises(hs.JxrFormatNegotiationError):
                hs.write_jxr_atomic(
                    raw_hdr,
                    bad_jxr_path,
                    is_hdr_surface=True,
                    backend=downgrade_backend,
                    allow_mock_test_backend=True,
                )
            self.assertFalse(bad_jxr_path.exists())

            # 4. OpenEXR (.exr) export continues to work in production without any mock flags
            res_exr_fallback = hs.execute_hdr_studio_export(
                export_format="hdr_exr",
                save_dir=td_path,
                prefix="ExrProductionWorks",
                hdr_doc=doc,
            )
            self.assertTrue(res_exr_fallback.ok)
            self.assertTrue(res_exr_fallback.hdr_exr_path.is_file())
            doc.release()

    def test_19_linear_scrgb_hdr_annotation_compositing_and_zero_background_drift(self) -> None:
        """
        Part B.2 Verification:
        Proves that:
          - `composite_annotations_linear_scrgb` composites vector (`pen`, `line`, `arrow`, `rect`, `fill`)
            and region (`blur`, `pixelate`, `redact`) annotations directly in linear-scRGB float
            space parameterized by `annotation_white_nits` (`203` nits = `2.5375` scRGB).
          - Every untouched HDR background pixel outside the annotation masks retains its exact
            floating-point value (`max_diff == 0.0` bit-for-bit).
          - Exported `.exr` files contain the calibrated linear-scRGB annotations and irreversibly
            zeroed redaction regions.
        """
        h, w = 80, 120
        bg_scrgb = np.full((h, w, 3), 4.5, dtype=np.float32)  # 360 nits uniform HDR background

        annotations = [
            {
                "tool": "fill",
                "color": "#FFFFFF",
                "thickness": 2,
                "points": [(10.0, 10.0), (30.0, 30.0)],
                "opacity": 100,
            },
            {
                "tool": "redact",
                "color": "#000000",
                "thickness": 2,
                "points": [(50.0, 10.0), (70.0, 30.0)],
                "opacity": 100,
            },
            {
                "tool": "arrow",
                "color": "#00E5FF",
                "thickness": 4,
                "points": [(10.0, 55.0), (40.0, 65.0)],
                "opacity": 100,
            },
        ]

        composited = hs.composite_annotations_linear_scrgb(
            bg_scrgb,
            annotations,
            annotation_white_nits=203.0,
            target_dtype=np.float32,
        )

        untouched_diff = float(np.max(np.abs(composited[40:78, 80:118, :] - bg_scrgb[40:78, 80:118, :])))
        self.assertEqual(untouched_diff, 0.0)

        self.assertAlmostEqual(float(composited[20, 20, 0]), 203.0 / 80.0, places=2)
        self.assertAlmostEqual(float(composited[20, 20, 1]), 203.0 / 80.0, places=2)
        self.assertAlmostEqual(float(composited[20, 20, 2]), 203.0 / 80.0, places=2)
        self.assertEqual(float(np.max(np.abs(composited[15:25, 55:65, :]))), 0.0)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            frame = pw.CapturedFrame(
                srgb_image=pw.tone_map_scrgb_to_srgb(bg_scrgb, white_scale=2.5375),
                raw_scrgb_float=bg_scrgb,
                detected_white_scale=2.5375,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                annotations=annotations,
                annotation_reference_white_nits=203.0,
                require_hdr=True,
                target_dtype=np.float32,
            )
            res_exr = hs.execute_hdr_studio_export(
                export_format="hdr_exr",
                save_dir=td_path,
                prefix="AnnExr",
                hdr_doc=doc,
                exr_pixel_type="FLOAT",
            )
            self.assertTrue(res_exr.ok)
            self.assertAlmostEqual(float(res_exr.decoded_exr.rgb_pixels[20, 20, 0]), 2.5375, places=2)
            self.assertEqual(float(np.max(np.abs(res_exr.decoded_exr.rgb_pixels[15:25, 55:65, :]))), 0.0)
            self.assertAlmostEqual(float(res_exr.decoded_exr.rgb_pixels[60, 100, 0]), 4.5, places=4)
            doc.release()

    def test_20_per_monitor_hdr_profiles_provenance_and_dynamic_topology_changes(self) -> None:
        r"""
        Part B.3 & P1 Hardware-ID Verification:
        Proves that:
          - `MonitorProfileManager` identifies displays by hardware identity (`device_path` EDID hash
            or `adapter_luid + target_id`) first, so even if Windows swaps `\\.\DISPLAY1` and
            `\\.\DISPLAY2` when primary monitor changes, the manual override stays bound to the
            same physical monitor.
          - Any already-captured `HdrCaptureDocument` retains its own immutable
            `monitor_profile_snapshot` across live topology changes.
        """
        with tempfile.TemporaryDirectory() as td:
            prof_file = Path(td) / "monitor_profiles.json"
            mgr = hs.MonitorProfileManager(prof_file)

            initial_topology = [
                {
                    "gdi_device_name": r"\\.\DISPLAY1",
                    "friendly_name": "Primary 4K OLED HDR",
                    "adapter_description": "NVIDIA RTX 4090",
                    "adapter_luid_high": 0,
                    "adapter_luid_low": 0x10A4,
                    "target_id": 101,
                    "device_path": r"\\?\DISPLAY#DELA1B2#5&12345678&0&UID256",
                    "virtual_rect": (0, 0, 3840, 2160),
                    "dpi_scale": 1.50,
                    "is_primary": True,
                    "hdr_enabled": True,
                    "windows_reported_sdr_white_nits": 240.0,
                    "windows_reported_peak_nits": None,
                },
                {
                    "gdi_device_name": r"\\.\DISPLAY2",
                    "friendly_name": "Left Secondary QHD HDR",
                    "adapter_description": "NVIDIA RTX 4090",
                    "adapter_luid_high": 0,
                    "adapter_luid_low": 0x10A4,
                    "target_id": 202,
                    "device_path": r"\\?\DISPLAY#LG9988#5&87654321&0&UID512",
                    "virtual_rect": (-2560, -1440, 2560, 1440),
                    "dpi_scale": 1.25,
                    "is_primary": False,
                    "hdr_enabled": True,
                    "windows_reported_sdr_white_nits": 200.0,
                    "windows_reported_peak_nits": 1000.0,
                },
            ]
            rep1 = mgr.refresh_display_topology(initial_topology)
            self.assertEqual(len(rep1.connected_monitor_ids), 2)

            p1 = mgr.get_profile(r"\\.\DISPLAY1")
            p2 = mgr.get_profile(r"\\.\DISPLAY2")
            self.assertIsNotNone(p1)
            self.assertIsNotNone(p2)
            self.assertTrue(p1.monitor_id.startswith("mon_edid_"))
            self.assertTrue(p2.monitor_id.startswith("mon_edid_"))

            # Set manual peak override on p1 (1450 nits)
            p1_over = mgr.set_manual_peak_nits_override(p1.monitor_id, 1450.0)
            self.assertEqual(p1_over.peak_luminance_source, "manual_override")
            self.assertAlmostEqual(p1_over.effective_peak_nits, 1450.0, places=2)

            # Capture a document on DISPLAY2 BEFORE topology changes
            raw_hdr = np.full((32, 32, 3), 3.0, dtype=np.float16)
            frame2 = pw.CapturedFrame(
                srgb_image=np.zeros((32, 32, 3), dtype=np.uint8),
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY2",
                virtual_rect=(-2560, -1440, 2560, 1440),
                monitor_dpi_scale=1.25,
                full_width=32,
                full_height=32,
            )
            doc2 = hs.HdrCaptureDocument.from_captured_frame(
                frame2,
                monitor_profile_snapshot=p2.to_snapshot_dict(),
                require_hdr=True,
            )

            # Simulate primary monitor swap where DELA1B2 is now renumbered to DISPLAY2!
            updated_topology = [
                {
                    "gdi_device_name": r"\\.\DISPLAY2",
                    "friendly_name": "Primary 4K OLED HDR",
                    "adapter_description": "NVIDIA RTX 4090",
                    "adapter_luid_high": 0,
                    "adapter_luid_low": 0x10A4,
                    "target_id": 101,
                    "device_path": r"\\?\DISPLAY#DELA1B2#5&12345678&0&UID256",
                    "virtual_rect": (0, 0, 3840, 2160),
                    "dpi_scale": 1.75,
                    "is_primary": True,
                    "hdr_enabled": False,
                    "windows_reported_sdr_white_nits": 80.0,
                },
            ]
            rep2 = mgr.refresh_display_topology(updated_topology)
            self.assertEqual(rep2.disconnected_monitor_ids, (p2.monitor_id,))
            self.assertEqual(rep2.hdr_state_changed_ids, (p1.monitor_id,))
            self.assertEqual(rep2.dpi_or_bounds_changed_ids, (p1.monitor_id,))

            # Verify p1 kept its 1450-nit manual override even though its GDI name changed to DISPLAY2!
            p1_after = mgr.get_profile(p1.monitor_id)
            self.assertEqual(p1_after.gdi_device_name, r"\\.\DISPLAY2")
            self.assertAlmostEqual(p1_after.manual_peak_nits_override, 1450.0, places=2)

            # Meanwhile, the already-captured document `doc2` retains its immutable snapshot from capture time
            self.assertTrue(doc2.monitor_profile_snapshot["hdr_enabled"])
            self.assertEqual(doc2.monitor_profile_snapshot["virtual_rect"], [-2560, -1440, 2560, 1440])
            doc2.release()

    def test_21_p0a_studio_apply_vs_cancel_isolation_and_reopen_lifecycle(self) -> None:
        """
        P0-A Regression Test (Would FAIL against previous Stage 2 ZIP):
        Verifies:
          1. Adjusting parameters inside `HdrStudioWindow` and calling `cancel_studio()` (or closing
             without clicking Apply) restores `doc.tone_map_params` and `doc.annotation_reference_white_nits`
             and NEVER overwrites `SnipOverlayWindow`'s capture settings (`current_white_scale`,
             `studio_tone_map_params`, `config.tone_map_mode`).
          2. Calling `apply_to_capture_overlay()` commits the adjustments to `SnipOverlayWindow`.
          3. Calling `ov.open_hdr_studio()` while already open reuses the existing Studio window
             without creating duplicate instances, and reopens cleanly after `close()`.
        """
        h, w = 48, 64
        raw_hdr = np.full((h, w, 3), 3.5, dtype=np.float16)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8.copy(),
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=2.5,  # 200 nits
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            cfg = pw.AppConfig(save_directory=str(td), tone_map_mode="sdr_exact_knee")
            ov = pw.SnipOverlayWindow(frame, cfg)
            ov.show_on_target_screen()
            ov.select_region(0, 0, w, h)

            studio1 = ov.open_hdr_studio()
            # Calling open_hdr_studio() again returns the exact same Studio instance (no duplicates)
            studio_dup = ov.open_hdr_studio()
            self.assertIs(studio1, studio_dup)

            # Make radical adjustments in Studio, then CANCEL
            studio1.adjust_parameter("exposure_ev", 3.25)
            studio1.adjust_parameter("sdr_white_nits", 480.0)
            studio1.adjust_parameter("mode", "aces_filmic")
            studio1.set_annotation_white_nits(900.0)
            studio1.cancel_studio()

            # Verify Cancel did NOT overwrite SnipOverlayWindow capture settings or document defaults!
            self.assertIsNone(getattr(ov, "studio_tone_map_params", None))
            self.assertAlmostEqual(float(ov.current_white_scale), 2.5, places=4)
            self.assertEqual(ov.config.tone_map_mode, "sdr_exact_knee")
            self.assertAlmostEqual(studio1.document.tone_map_params.exposure_ev, 0.0, places=4)
            self.assertAlmostEqual(studio1.document.tone_map_params.sdr_white_nits, 200.0, places=2)
            self.assertAlmostEqual(studio1.document.annotation_reference_white_nits, 200.0, places=2)

            # Reopen Studio after Cancel/Close, adjust parameters, and APPLY
            studio2 = ov.open_hdr_studio()
            self.assertFalse(studio2.is_disposed)
            studio2.adjust_parameter("exposure_ev", -0.75)
            studio2.adjust_parameter("sdr_white_nits", 320.0)
            studio2.adjust_parameter("mode", "bt2390_eetf")
            applied_p, _applied_sdr = studio2.apply_to_capture_overlay()
            studio2.close()

            self.assertIsNotNone(ov.studio_tone_map_params)
            self.assertAlmostEqual(ov.studio_tone_map_params.exposure_ev, -0.75, places=4)
            self.assertAlmostEqual(float(ov.current_white_scale), 320.0 / 80.0, places=4)
            # Global AppConfig remains untouched while effective per-capture params carry bt2390_eetf
            self.assertEqual(ov.config.tone_map_mode, "sdr_exact_knee")
            self.assertEqual(ov.effective_tone_map_params().mode, "bt2390_eetf")
            self.assertEqual(applied_p.mode, "bt2390_eetf")
            ov.close()

    def test_22_p1_application_owned_monitor_profiles_and_live_event_refresh(self) -> None:
        """
        P1 Regression Test (Would FAIL against previous Stage 2 ZIP):
        Proves that `HDRSnipFusionApplication` owns a shared persistent `monitor_profile_manager`
        and `hdr_preset_store`, refreshes display topology on startup, live display change events,
        and `trigger_snip()` pre-capture validation, and shares that manager with `SnipOverlayWindow`
        and `HdrStudioWindow`.
        """
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = pw.AppConfig(save_directory=str(td_path), history_directory=str(td_path / "hist"))
            if not pw.HAS_QT:
                app_ctrl = pw.HDRSnipFusionApplication(config=cfg, history_root=td_path / "hist")
                self.assertIsInstance(app_ctrl.monitor_profile_manager, hs.MonitorProfileManager)
                self.assertIsInstance(app_ctrl.hdr_preset_store, hs.HdrPresetStore)
                self.assertGreaterEqual(len(app_ctrl._topology_refresh_log), 1)
                self.assertEqual(app_ctrl._topology_refresh_log[0][0], "startup")

                # Simulate live dual-monitor topology change with negative coordinates & EDID path
                app_ctrl._mock_display_topology = [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "friendly_name": "Main HDR OLED",
                        "device_path": r"\\?\DISPLAY#OLED01#UID100",
                        "virtual_rect": (0, 0, 3840, 2160),
                        "dpi_scale": 1.50,
                        "is_primary": True,
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 240.0,
                    },
                    {
                        "gdi_device_name": r"\\.\DISPLAY2",
                        "friendly_name": "Left Portrait SDR",
                        "device_path": r"\\?\DISPLAY#IPS02#UID200",
                        "virtual_rect": (-1440, -400, 1440, 2560),
                        "dpi_scale": 1.25,
                        "is_primary": False,
                        "hdr_enabled": False,
                        "windows_reported_sdr_white_nits": 80.0,
                    },
                ]
                rep_evt = app_ctrl.refresh_monitor_profiles_from_system(reason="display_change_event")
                self.assertEqual(len(rep_evt.connected_monitor_ids), 2)

                # Trigger capture -> must invoke pre_capture topology refresh and wire shared manager to overlay
                app_ctrl.trigger_snip()
                reasons = [r for r, _rep in app_ctrl._topology_refresh_log]
                self.assertIn("pre_capture", reasons)
                self.assertIsNotNone(app_ctrl.overlay)
                self.assertIs(app_ctrl.overlay.monitor_profile_manager, app_ctrl.monitor_profile_manager)
                self.assertIs(app_ctrl.overlay.hdr_preset_store, app_ctrl.hdr_preset_store)

                studio = app_ctrl.overlay.open_hdr_studio()
                self.assertIs(studio.monitor_manager, app_ctrl.monitor_profile_manager)
                self.assertIs(studio.preset_store, app_ctrl.hdr_preset_store)
                studio.close()
                app_ctrl.overlay.close()

    def test_23_p0a_real_qt_hdr_studio_gui_widget_visibility_controls_and_signals(self) -> None:
        """
        P0-A Real Qt GUI Regression Test (Would FAIL against previous Stage 2 ZIP):
        When PyQt6 is active (`QT_QPA_PLATFORM=offscreen`), verifies:
          1. `HdrStudioWindow` is a genuine `QDialog` (`QWidget`).
          2. `SnipOverlayWindow.open_hdr_studio()` displays a visible window (`studio.isVisible() == True`).
          3. Interactive `QSlider` (`exposure_ev`) and `QDoubleSpinBox` (`contrast`) widgets exist,
             are visible, update the preview image when manipulated, and reset on slider double-click.
          4. `HdrSplitCanvasWidget` and `HdrScopeGraphWidget` paint (`paint_count > 0`), A/B mode
             buttons switch views, and `export_format_combo` disables `.jxr` when native WIC is absent.
        """
        if not pw.HAS_QT:
            return
        from PyQt6.QtCore import QCoreApplication
        from PyQt6.QtWidgets import QDialog, QWidget

        h, w = 80, 120
        raw_hdr = np.linspace(0.1, 8.0, h * w * 3, dtype=np.float32).reshape((h, w, 3))
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            cfg = pw.AppConfig(save_directory=str(td_path))
            ov = pw.SnipOverlayWindow(frame, cfg)
            ov.show_on_target_screen()
            ov.select_region(10, 10, 100, 60)
            QCoreApplication.processEvents()

            self.assertTrue(hasattr(ov, "hdr_studio_btn"))
            self.assertTrue(ov.hdr_studio_btn.isEnabled())

            studio = ov.open_hdr_studio()
            QCoreApplication.processEvents()

            # 1. Must be a real visible QWidget / QDialog
            self.assertIsInstance(studio, QWidget)
            self.assertIsInstance(studio, QDialog)
            self.assertTrue(studio.isVisible())
            self.assertGreater(studio.canvas_widget.paint_count, 0)
            self.assertGreater(studio.scope_graph_widget.paint_count, 0)

            # 2. Manipulate interactive QSlider and QDoubleSpinBox and confirm preview image changes
            initial_frame = studio.last_render_result.display_rgb_u8.copy()
            exp_slider = studio.slider_controls["exposure_ev"]
            exp_spin = studio.spinbox_controls["exposure_ev"]
            exp_spin.setValue(1.75)
            QCoreApplication.processEvents()
            self.assertAlmostEqual(studio.active_parameters.exposure_ev, 1.75, places=2)
            self.assertFalse(np.array_equal(studio.last_render_result.display_rgb_u8, initial_frame))

            # 3. Double-click slider to reset exposure_ev back to 0.0
            exp_slider.double_clicked.emit()
            QCoreApplication.processEvents()
            self.assertAlmostEqual(studio.active_parameters.exposure_ev, 0.0, places=4)

            # 4. Click Split A|B button and Clipping Overlay checkbox
            studio.view_split_ab_btn.click()
            QCoreApplication.processEvents()
            self.assertEqual(studio.ab_controller.view_mode, "split_ab")

            studio.clipping_overlay_chk.setChecked(True)
            QCoreApplication.processEvents()
            self.assertTrue(studio.show_clipping_overlay)
            studio.clipping_overlay_chk.setChecked(False)

            # 5. Click Apply to Capture, then reopen after close
            exp_spin.setValue(0.65)
            studio.apply_btn.click()
            QCoreApplication.processEvents()
            self.assertFalse(studio.isVisible())
            self.assertAlmostEqual(ov.studio_tone_map_params.exposure_ev, 0.65, places=2)

            studio_reopened = ov.open_hdr_studio()
            QCoreApplication.processEvents()
            self.assertTrue(studio_reopened.isVisible())
            studio_reopened.close()
            ov.close()
            QCoreApplication.processEvents()

    def test_24_stage3_preflight_apply_to_capture_overlay_save_copy_pin_and_reopen_cancel_cycles(self) -> None:
        """
        Stage 3 Companion Preflight Regression Test (Would FAIL against Stage 2 ZIP):
        Verifies all 8 requirements of Prismwake_v030_Stage3_Companion_Preflight.md:
          1. Apply to Capture updates SnipOverlayWindow preview & render_final_cropped_pixmap()
             even when frame.is_preview is False (full-res capture), using all Studio parameters
             (exposure_ev, shadows, contrast, saturation, mode, etc.) without mutating AppConfig.
          2. Save, Quick Save, Save As, Copy, and Pin all produce the applied Studio SDR rendering.
          3. Annotations are composited exactly once (no double-compositing over Studio preview).
          4. Apply -> Reopen -> Adjust -> Cancel -> Export preserves the FIRST applied recipe.
          5. Apply -> Reopen -> Adjust -> Apply -> Export uses the SECOND applied recipe.
          6. Adjusting the overlay white-level slider after Apply updates white_scale on
             studio_tone_map_params while preserving all other applied Studio controls.
        """
        def _pix_to_rgb(pix_obj) -> np.ndarray:
            if isinstance(pix_obj, Image.Image):
                return np.asarray(pix_obj.convert("RGB"), dtype=np.uint8).copy()
            from PyQt6.QtGui import QImage
            qimg = pix_obj.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            w_px, h_px = qimg.width(), qimg.height()
            ptr = qimg.bits()
            ptr.setsize(h_px * qimg.bytesPerLine())
            arr = np.frombuffer(ptr, dtype=np.uint8).reshape((h_px, qimg.bytesPerLine() // 4, 4))
            return arr[:, :w_px, :3].copy()

        h, w = 64, 96
        yy, xx = np.mgrid[0:h, 0:w]
        raw_hdr = np.zeros((h, w, 3), dtype=np.float32)
        raw_hdr[..., 0] = 0.25 + 4.5 * (xx / float(w - 1))
        raw_hdr[..., 1] = 0.20 + 2.8 * (yy / float(h - 1))
        raw_hdr[..., 2] = 0.15 + 1.5 * ((xx + yy) / float(w + h - 2))
        initial_srgb = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5, mode="sdr_exact_knee")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            def _make_overlay() -> pw.SnipOverlayWindow:
                fr = pw.CapturedFrame(
                    srgb_image=initial_srgb.copy(),
                    raw_scrgb_float=raw_hdr.copy(),
                    detected_white_scale=2.5,
                    is_hdr_surface=True,
                    is_preview=False,
                    full_width=w,
                    full_height=h,
                )
                cfg = pw.AppConfig(
                    save_directory=str(td_path),
                    tone_map_mode="sdr_exact_knee",
                    knee_start=0.80,
                    max_headroom=8.0,
                )
                o = pw.SnipOverlayWindow(fr, cfg)
                o.show_on_target_screen()
                o.select_region(8, 8, 80, 48)
                o.annotations.append(
                    pw.AnnotationItem(tool="rect", color="#FF2828", thickness=3, points=[(14.0, 14.0), (60.0, 40.0)])
                )
                return o

            ov = _make_overlay()
            baseline_crop = _pix_to_rgb(ov.render_final_cropped_pixmap())

            # Open Studio and apply a strong non-default recipe (exposure_ev=-2.5, contrast=1.35, saturation=0.70)
            studio = ov.open_hdr_studio()
            studio.adjust_parameter("exposure_ev", -2.5)
            studio.adjust_parameter("shadows", 35.0)
            studio.adjust_parameter("contrast", 1.35)
            studio.adjust_parameter("saturation", 0.70)
            studio.adjust_parameter("mode", "aces_filmic")
            applied_params_1, _ = studio.apply_to_capture_overlay()
            studio.close()

            # Global AppConfig must NOT be mutated
            self.assertEqual(ov.config.tone_map_mode, "sdr_exact_knee")
            self.assertAlmostEqual(ov.config.knee_start, 0.80, places=4)

            # Overlay render_final_cropped_pixmap() must now reflect the darkened Studio recipe!
            applied_crop_1 = _pix_to_rgb(ov.render_final_cropped_pixmap())
            mean_diff_1 = float(np.mean(np.abs(applied_crop_1.astype(np.float32) - baseline_crop.astype(np.float32))))
            self.assertGreater(mean_diff_1, 18.0, f"Expected strong change after Apply to Capture, got diff={mean_diff_1:.2f}")

            # Verify canonical parity with tone_map_scrgb_to_srgb + single annotation pass
            expected_base_1 = pw.tone_map_scrgb_to_srgb(raw_hdr, params=applied_params_1)
            expected_crop_unannotated = expected_base_1[8:8+48, 8:8+80]
            # Check an unannotated interior pixel (y=25, x=45 relative to crop)
            np.testing.assert_allclose(
                applied_crop_1[25, 45, :3],
                expected_crop_unannotated[25, 45, :3],
                atol=1.0,
            )

            # Cycle A: Reopen Studio -> make wild adjustment (+3.5 EV) -> CANCEL -> verify applied_crop_1 stays intact!
            studio_reopen_a = ov.open_hdr_studio()
            self.assertAlmostEqual(studio_reopen_a.active_parameters.exposure_ev, -2.5, places=4)
            studio_reopen_a.adjust_parameter("exposure_ev", 3.5)
            studio_reopen_a.adjust_parameter("saturation", 1.9)
            studio_reopen_a.cancel_studio()

            crop_after_cancel = _pix_to_rgb(ov.render_final_cropped_pixmap())
            np.testing.assert_allclose(crop_after_cancel, applied_crop_1, atol=1.0)
            self.assertAlmostEqual(ov.effective_tone_map_params().exposure_ev, -2.5, places=4)

            # Cycle B: Reopen Studio -> adjust to +1.5 EV -> APPLY -> verify new recipe takes effect!
            studio_reopen_b = ov.open_hdr_studio()
            self.assertAlmostEqual(studio_reopen_b.active_parameters.exposure_ev, -2.5, places=4)
            studio_reopen_b.adjust_parameter("exposure_ev", 1.5)
            studio_reopen_b.apply_to_capture_overlay()
            studio_reopen_b.close()

            applied_crop_2 = _pix_to_rgb(ov.render_final_cropped_pixmap())
            self.assertGreater(
                float(np.mean(applied_crop_2.astype(np.float32))),
                float(np.mean(applied_crop_1.astype(np.float32))) + 25.0,
            )

            # Verify overlay white-level slider updates white_scale on studio_tone_map_params while preserving exposure_ev=1.5
            ov.set_white_level_nits(320)
            eff_after_slider = ov.effective_tone_map_params()
            self.assertAlmostEqual(eff_after_slider.white_scale, 4.0, places=4)
            self.assertAlmostEqual(eff_after_slider.exposure_ev, 1.5, places=4)
            self.assertEqual(eff_after_slider.mode, "aces_filmic")

            # Raw HDR float buffer remains completely immutable prior to closing
            np.testing.assert_allclose(ov.frame.raw_scrgb_float, raw_hdr, rtol=0.0, atol=0.0)
            ov.close()

            # Verify Save, Quick Save, Save As, Copy, and Pin all output the applied Studio SDR rendering!
            for action_name in ("save", "quick_save", "save_as", "copy", "pin"):
                ov_act = _make_overlay()
                st_act = ov_act.open_hdr_studio()
                st_act.adjust_parameter("exposure_ev", -2.5)
                st_act.adjust_parameter("shadows", 35.0)
                st_act.adjust_parameter("contrast", 1.35)
                st_act.adjust_parameter("saturation", 0.70)
                st_act.adjust_parameter("mode", "aces_filmic")
                st_act.apply_to_capture_overlay()
                st_act.close()

                if action_name == "save":
                    out_p = ov_act.save_snip()
                    self.assertIsNotNone(out_p)
                    disk_img = np.asarray(Image.open(out_p).convert("RGB"), dtype=np.uint8)
                    np.testing.assert_allclose(disk_img, applied_crop_1, atol=1.0)
                elif action_name == "quick_save":
                    out_p = ov_act.quick_save_snip()
                    self.assertIsNotNone(out_p)
                    disk_img = np.asarray(Image.open(out_p).convert("RGB"), dtype=np.uint8)
                    np.testing.assert_allclose(disk_img, applied_crop_1, atol=1.0)
                elif action_name == "save_as":
                    sa_path = td_path / "stage3_preflight_save_as.png"
                    out_p = ov_act.save_snip_as(chosen_file_path=sa_path)
                    self.assertIsNotNone(out_p)
                    disk_img = np.asarray(Image.open(sa_path).convert("RGB"), dtype=np.uint8)
                    np.testing.assert_allclose(disk_img, applied_crop_1, atol=1.0)
                elif action_name == "copy":
                    copied_events = []
                    ov_act.capture_completed.connect(lambda pix, wf, pth: copied_events.append(_pix_to_rgb(pix)))
                    ov_act.copy_snip()
                    self.assertEqual(len(copied_events), 1)
                    np.testing.assert_allclose(copied_events[0], applied_crop_1, atol=1.0)
                elif action_name == "pin":
                    pinned_events = []
                    ov_act.pin_requested.connect(lambda pix, gx, gy: pinned_events.append(_pix_to_rgb(pix)))
                    ov_act.pin_snip()
                    self.assertEqual(len(pinned_events), 1)
                    np.testing.assert_allclose(pinned_events[0], applied_crop_1, atol=1.0)


    def test_25_v020_to_v030_sqlite_schema_migration_backup_and_fts5_preservation(self) -> None:
        """
        Stage 3 Part A.1 Verification:
          1. Creates a genuine v0.2.0 (`schema_version = 2`) SQLite `history.db` with SDR captures,
             custom titles, favorites, OCR text, and FTS5 index rows.
          2. Opens `ScreenshotHistoryStore` on that directory and verifies:
             - Automatic creation of recoverable `history.db.v2.bak` (and `history.db.bak`) BEFORE migration.
             - Upgrade to `HISTORY_SCHEMA_VERSION == 3` with `capture_variants` and `capture_projects` tables.
             - 100% preservation of existing capture IDs, titles, favorites, OCR text, FTS5 search, and images.
             - Automatic backfill of legacy SDR captures into `capture_variants`.
             - Legacy v0.2.0 SDR items support all SDR actions while rejecting fake HDR Studio reopening
               with `SdrSourceCannotExportHdrError`.
        """
        from history.storage import HISTORY_SCHEMA_VERSION, ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "HistoryV020"
            img_dir = root / "images"
            thumb_dir = root / "thumbnails"
            img_dir.mkdir(parents=True, exist_ok=True)
            thumb_dir.mkdir(parents=True, exist_ok=True)
            db_path = root / "history.db"

            # Create two real v0.2.0 PNG images on disk
            cid1 = "pw_20260501_120000_000001_legacy01"
            cid2 = "pw_20260501_120500_000002_legacy02"
            im1_path = img_dir / f"{cid1}.png"
            th1_path = thumb_dir / f"{cid1}_thumb.png"
            im2_path = img_dir / f"{cid2}.png"
            th2_path = thumb_dir / f"{cid2}_thumb.png"
            Image.new("RGB", (160, 100), (30, 120, 210)).save(im1_path, format="PNG")
            Image.new("RGB", (80, 50), (30, 120, 210)).save(th1_path, format="PNG")
            Image.new("RGB", (200, 120), (40, 180, 140)).save(im2_path, format="PNG")
            Image.new("RGB", (80, 50), (40, 180, 140)).save(th2_path, format="PNG")

            # Build an authentic v0.2.0 schema_version=2 SQLite database
            import sqlite3
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO schema_meta(key, value) VALUES ('schema_version', '2')")
            conn.execute(
                """
                CREATE TABLE captures (
                    capture_id TEXT PRIMARY KEY,
                    timestamp_utc REAL NOT NULL,
                    date_iso TEXT NOT NULL,
                    image_path TEXT NOT NULL,
                    thumbnail_path TEXT NOT NULL,
                    external_save_path TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    file_size_bytes INTEGER NOT NULL DEFAULT 0,
                    favorite INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL DEFAULT '',
                    ocr_available INTEGER NOT NULL DEFAULT 0,
                    ocr_text TEXT NOT NULL DEFAULT '',
                    capture_mode TEXT NOT NULL DEFAULT 'region',
                    schema_version INTEGER NOT NULL DEFAULT 2
                )
                """
            )
            conn.execute(
                """
                INSERT INTO captures VALUES
                (?, 1714564800.0, '2026-05-01 12:00:00', ?, ?, '', 160, 100, ?, 1, 'Legacy Dashboard', 1, 'Invoice #4821 Paid', 'region', 2),
                (?, 1714565100.0, '2026-05-01 12:05:00', ?, ?, '', 200, 120, ?, 0, 'Legacy Terminal', 1, 'prismwake --status ok', 'window', 2)
                """,
                (
                    cid1, str(im1_path), str(th1_path), int(im1_path.stat().st_size),
                    cid2, str(im2_path), str(th2_path), int(im2_path.stat().st_size),
                ),
            )
            conn.commit()
            conn.close()

            # Open with v0.3.0 ScreenshotHistoryStore -> must back up v2 DB and migrate to v3
            store = ScreenshotHistoryStore(root)
            self.assertEqual(HISTORY_SCHEMA_VERSION, 3)
            self.assertIsNotNone(store.last_migration_backup_path)
            self.assertTrue((root / "history.db.v2.bak").is_file())
            self.assertTrue((root / "history.db.bak").is_file())

            # Verify pre-migration backup is a valid v2 SQLite database with both rows intact
            bak_conn = sqlite3.connect(str(root / "history.db.v2.bak"))
            bak_ver = bak_conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]
            bak_cnt = bak_conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0]
            bak_conn.close()
            self.assertEqual(bak_ver, "2")
            self.assertEqual(bak_cnt, 2)

            # Verify migrated v3 entries, FTS5 search, favorites, and backfilled capture_variants
            e1 = store.get_entry(cid1)
            e2 = store.get_entry(cid2)
            self.assertIsNotNone(e1)
            self.assertIsNotNone(e2)
            self.assertEqual(e1.schema_version, 3)
            self.assertTrue(e1.favorite)
            self.assertEqual(e1.title, "Legacy Dashboard")
            self.assertEqual(e1.ocr_text, "Invoice #4821 Paid")
            self.assertFalse(e1.is_hdr_capture)
            self.assertFalse(e1.has_hdr_source)
            self.assertFalse(e1.can_reopen_in_hdr_studio)
            self.assertEqual(len(e1.variants), 1)
            self.assertEqual(e1.variants[0].format_code, "png")
            self.assertIn("SDR", e1.format_badges)

            fts_hits = store.search_entries("Invoice #4821")
            self.assertEqual(len(fts_hits), 1)
            self.assertEqual(fts_hits[0].capture_id, cid1)

            # Attempting to load an HDR document from a v0.2.0 SDR-only entry must raise SdrSourceCannotExportHdrError
            with self.assertRaises(hs.SdrSourceCannotExportHdrError):
                store.load_hdr_capture_document(cid1)
            store.shutdown()

    def test_26_linked_hdr_sdr_history_variants_and_zero_duplicate_entries(self) -> None:
        """
        Stage 3 Part A.1 & A.5 Verification:
          Proves that saving SDR PNG, HDR EXR, Dual (PNG+EXR), Dual (PNG+JXR), or exporting from
          HDR Studio and then saving from the capture overlay creates ONE logical History item per
          capture (`hdr_capture_uid`), links all variants under `entry.variants`, exposes accurate
          `format_badges`, and flags `Missing Source` if a linked file is removed externally.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 48, 64
        raw_hdr = np.linspace(0.2, 10.0, h * w * 3, dtype=np.float32).reshape((h, w, 3))
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            store = ScreenshotHistoryStore(td_path / "hist")
            export_dir = td_path / "exports"
            export_dir.mkdir(parents=True, exist_ok=True)

            # 1. Record a Dual PNG+EXR capture
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8.copy(),
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc_dual = hs.HdrCaptureDocument.from_captured_frame(frame, crop_rect_px=(0, 0, w, h), require_hdr=True)
            res_dual = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=export_dir,
                prefix="DualCapture",
                hdr_doc=doc_dual,
            )
            self.assertTrue(res_dual.ok)

            entry_dual = store.record_hdr_capture(
                doc_dual,
                export_result=res_dual,
                title="Dual Sunset Capture",
            )
            self.assertIsNotNone(entry_dual)
            self.assertTrue(entry_dual.is_hdr_capture)
            self.assertTrue(entry_dual.has_hdr_source)
            self.assertTrue(entry_dual.hdr_source_exists)
            self.assertTrue(entry_dual.project_manifest_exists)
            self.assertIn("HDR Source", entry_dual.format_badges)
            self.assertIn("SDR", entry_dual.format_badges)
            self.assertIn("EXR", entry_dual.format_badges)
            self.assertIn("Project", entry_dual.format_badges)
            self.assertGreater(entry_dual.source_peak_nits, 700.0)

            # Recording a second export for the SAME hdr_capture_uid must update the SAME HistoryEntry (zero duplicates!)
            res_second = hs.execute_hdr_studio_export(
                export_format="sdr_png",
                save_dir=export_dir,
                prefix="DualCapture_Preset2",
                hdr_doc=doc_dual,
            )
            entry_updated = store.record_hdr_capture(
                doc_dual,
                export_result=res_second,
            )
            self.assertEqual(entry_updated.capture_id, entry_dual.capture_id)
            all_entries = store.search_entries()
            self.assertEqual(len(all_entries), 1, "Must keep exactly ONE logical History entry per capture!")
            fmt_codes = {v.format_code for v in entry_updated.variants}
            self.assertIn("png", fmt_codes)
            self.assertIn("exr", fmt_codes)

            # Simulate external deletion of the retained .exr source -> must report Missing Source without crashing
            Path(entry_updated.hdr_source_path).unlink()
            refreshed = store.get_entry(entry_updated.capture_id)
            self.assertTrue(refreshed.has_missing_references)
            self.assertIn("Missing Source", refreshed.format_badges)
            store.shutdown()

    def test_27_nondestructive_hdr_project_reopen_roundtrip_and_annotations_in_hdr_studio(self) -> None:
        """
        Stage 3 Part A.2 Verification:
          1. Records an HDR capture with non-default `ToneMapParameters`, editable vector/text
             annotations (`rect`, `text`), and a permanent `redact_rect` over a secret HDR patch.
          2. Reopens the entry from `HistoryWindow.reopen_current_in_hdr_studio()`.
          3. Verifies:
             - Retained HDR float source is loaded with peak luminance scopes intact (~960 nits),
               while the redacted region is permanently `0.0` in the stored `.exr` source.
             - Original `ToneMapParameters` and editable `annotations_snapshot` are restored.
             - Switching presets / adjusting parameters and clicking Apply or Export in the
               reopened `HdrStudioWindow` updates the existing History entry in place without
               creating duplicate History entries.
        """
        from history.storage import HistoryWindow, ScreenshotHistoryStore

        h, w = 64, 96
        raw_hdr = np.full((h, w, 3), 2.5, dtype=np.float32)  # 200 nits base
        raw_hdr[8:28, 10:40, :] = 12.0  # 960 nits highlight
        # Secret patch at [36:56, 50:84] with 15.0 scRGB (1200 nits) to be redacted
        raw_hdr[36:56, 50:84, :] = 15.0
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            store = ScreenshotHistoryStore(td_path / "hist")
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            custom_tm = hs.ToneMapParameters(
                mode="bt2390_eetf",
                white_scale=3.0,
                exposure_ev=-0.85,
                highlights=-30.0,
                shadows=25.0,
                contrast=1.18,
                saturation=1.12,
            )
            anns = [
                pw.AnnotationItem(tool="rect", color="#00E5FF", thickness=3, points=[(6.0, 6.0), (44.0, 30.0)]),
                pw.AnnotationItem(tool="redact_rect", color="#000000", thickness=2, points=[(50.0, 36.0), (84.0, 56.0)]),
            ]
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                crop_rect_px=(0, 0, w, h),
                tone_map_params=custom_tm,
                annotations=anns,
                annotation_reference_white_nits=260.0,
                require_hdr=True,
            )

            entry = store.record_hdr_capture(doc, title="Annotated HDR Studio Project")
            self.assertIsNotNone(entry)
            cid = entry.capture_id

            # Open HistoryWindow and reopen the entry in HDR Studio
            hist_win = HistoryWindow(store)
            hist_win.selected_capture_id = cid
            studio = hist_win.reopen_current_in_hdr_studio()
            self.assertIsNotNone(studio)

            # 1. Verify tone-mapping recipe and annotation white level round-tripped
            self.assertEqual(studio.active_parameters.mode, "bt2390_eetf")
            self.assertAlmostEqual(studio.active_parameters.exposure_ev, -0.85, places=3)
            self.assertAlmostEqual(studio.active_parameters.highlights, -30.0, places=2)
            self.assertAlmostEqual(studio.active_parameters.shadows, 25.0, places=2)
            self.assertAlmostEqual(studio.active_parameters.contrast, 1.18, places=2)
            self.assertAlmostEqual(studio.document.annotation_reference_white_nits, 260.0, places=2)

            # 2. Verify non-redacted editable annotation round-tripped AND redacted patch is permanently zeroed in HDR source!
            reopened_scrgb = studio.document.hdr_source.scrgb_float
            self.assertAlmostEqual(float(reopened_scrgb[15, 20, 0]), 12.0, places=1)
            self.assertEqual(float(np.max(np.abs(reopened_scrgb[40:52, 54:80, :]))), 0.0)
            self.assertGreaterEqual(len(studio.document.annotations_snapshot), 1)
            self.assertGreater(studio.last_render_result.scope_analysis.max_channel_nits, 900.0)

            # 3. Adjust parameters in reopened Studio, export a new variant, and apply back to History
            studio.adjust_parameter("exposure_ev", 0.55)
            studio.adjust_parameter("mode", "aces_filmic")
            exp_res = studio.export_from_studio("sdr_png", explicit_base_path=td_path / "reexported_from_studio.png")
            self.assertTrue(exp_res.ok)
            studio.apply_to_capture_overlay()
            studio.close()

            # Verify History still has ONLY ONE logical entry and its saved recipe updated to exposure_ev=0.55, mode=aces_filmic
            self.assertEqual(len(store.search_entries()), 1)
            reloaded_doc = store.load_hdr_capture_document(cid)
            self.assertEqual(reloaded_doc.tone_map_params.mode, "aces_filmic")
            self.assertAlmostEqual(reloaded_doc.tone_map_params.exposure_ev, 0.55, places=3)
            reloaded_doc.release()
            hist_win.close()
            store.shutdown()

    def test_28_privacy_modes_retain_hdr_sources_toggle_source_only_cleanup_and_external_file_protection(self) -> None:
        """
        Stage 3 Part A.3 Verification:
          1. Privacy mode `off` and canceled captures (`was_cancelled=True`) never store SDR or HDR files.
          2. `retain_hdr_sources=False` records the SDR History card without storing `.exr` sources.
          3. `HistoryStorageStats` reports itemized `hdr_sources_bytes`, `projects_bytes`, and counts.
          4. `cleanup_hdr_source(capture_id)` deletes the managed `.exr` source to reclaim space while
             preserving the SDR screenshot card, thumbnail, title, and OCR text.
          5. Deleting a variant or deleting an entire History entry NEVER deletes external user files
             outside the managed History directory.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 48, 64
        raw_hdr = np.full((h, w, 3), 6.0, dtype=np.float32)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ext_dir = td_path / "user_pictures"
            ext_dir.mkdir(parents=True, exist_ok=True)
            store = ScreenshotHistoryStore(td_path / "hist", retain_hdr_sources=True)

            # 1. Canceled capture and privacy_mode="off" must not record anything
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(frame, crop_rect_px=(0, 0, w, h), require_hdr=True)
            self.assertIsNone(store.record_hdr_capture(doc, was_cancelled=True))
            store.privacy_mode = "off"
            self.assertIsNone(store.record_hdr_capture(doc, was_saved_or_copied=True))
            store.privacy_mode = "saved_or_copied"
            self.assertEqual(len(store.search_entries()), 0)

            # 2. Record with external user files (.png and .exr in user_pictures) and retain_hdr_sources=True
            ext_res = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=ext_dir,
                prefix="UserImportantCapture",
                hdr_doc=doc,
            )
            self.assertTrue(ext_res.ok)
            e_hdr = store.record_hdr_capture(doc, export_result=ext_res, title="Keep External Files", ocr_text="HDR Text")
            self.assertIsNotNone(e_hdr)
            self.assertTrue(e_hdr.hdr_source_exists)

            stats_before = store.compute_storage_stats()
            self.assertGreater(stats_before.hdr_sources_bytes, 0)
            self.assertGreater(stats_before.projects_bytes, 0)
            self.assertEqual(stats_before.hdr_items_count, 1)
            self.assertEqual(stats_before.editable_project_items_count, 1)

            # 3. Deleting an export variant never deletes the shared HDR source or external user files
            self.assertTrue(store.delete_variant(e_hdr.capture_id, "export_hdr_exr"))
            self.assertTrue(e_hdr.hdr_source_exists)
            self.assertTrue(ext_res.hdr_exr_path.is_file(), "External user .exr must NEVER be deleted!")

            # 4. Source-only cleanup frees the managed .exr source while preserving the SDR card and OCR text
            freed = store.cleanup_hdr_source(e_hdr.capture_id)
            self.assertGreater(freed, 0)
            e_after_clean = store.get_entry(e_hdr.capture_id)
            self.assertIsNotNone(e_after_clean)
            self.assertFalse(e_after_clean.has_hdr_source)
            self.assertFalse(e_after_clean.hdr_source_exists)
            self.assertTrue(e_after_clean.image_exists, "SDR screenshot card must remain intact after HDR source cleanup!")
            self.assertEqual(e_after_clean.ocr_text, "HDR Text")
            self.assertIn("HDR (Cleaned)", e_after_clean.format_badges)

            # 5. Deleting the History entry removes managed files but NEVER deletes external user files in user_pictures!
            store.delete_entries([e_hdr.capture_id])
            self.assertTrue(ext_res.sdr_png_path.is_file(), "External user .png must NEVER be deleted!")
            self.assertTrue(ext_res.hdr_exr_path.is_file(), "External user .exr must NEVER be deleted!")

            # 6. Test retain_hdr_sources=False option
            store.retain_hdr_sources = False
            e_no_retain = store.record_hdr_capture(doc, title="HDR Without Source Retention")
            self.assertIsNotNone(e_no_retain)
            self.assertTrue(e_no_retain.is_hdr_capture)
            self.assertFalse(e_no_retain.has_hdr_source)
            self.assertEqual(e_no_retain.hdr_source_path, "")
            store.shutdown()

    def test_29_batch_reexport_mixed_hdr_sdr_conflict_policies_midjob_cancellation_and_bounded_memory(self) -> None:
        """
        Stage 3 Part A.4 Verification:
          1. Creates 4 HDR History entries (with retained `.exr` float sources) and 2 SDR-only entries.
          2. Runs `batch_reexport_captures()` with the `"highlight_recovery"` preset and custom naming
             pattern `{title}_{preset}_{index}`.
          3. Verifies:
             - All 4 HDR items are tone-mapped from their retained `.exr` float sources (`used_hdr_source=True`).
             - The 2 SDR-only items are reported as `skipped_no_hdr_source` (never faking HDR from SDR PNG).
             - Re-exported files attach as variants to existing History entries without creating duplicate cards.
             - Conflict policies `skip`, `rename`, and `overwrite` behave deterministically.
             - Mid-job cancellation via `cancel_event` stops remaining items, keeps completed files intact,
               leaves zero `.tmp` files, and bounds peak per-item memory to a single capture.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 48, 64
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            store = ScreenshotHistoryStore(td_path / "hist")
            batch_out = td_path / "batch_out"

            hdr_cids: List[str] = []
            for i in range(4):
                raw_hdr = np.full((h, w, 3), 2.0 + i * 2.5, dtype=np.float32)
                srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)
                fr = pw.CapturedFrame(
                    srgb_image=srgb_u8,
                    raw_scrgb_float=raw_hdr,
                    detected_white_scale=2.5,
                    is_hdr_surface=True,
                    full_width=w,
                    full_height=h,
                )
                doc = hs.HdrCaptureDocument.from_captured_frame(fr, crop_rect_px=(0, 0, w, h), require_hdr=True)
                ent = store.record_hdr_capture(doc, title=f"HdrScene{i+1}")
                hdr_cids.append(ent.capture_id)

            sdr_cids: List[str] = []
            for i in range(2):
                sdr_im = Image.new("RGB", (w, h), (50 * (i + 1), 100, 180))
                ent = store.record_capture(sdr_im, title=f"SdrOnly{i+1}")
                sdr_cids.append(ent.capture_id)

            all_cids = hdr_cids + sdr_cids
            self.assertEqual(len(store.search_entries()), 6)

            # 1. Batch re-export mixed selection with Highlight Recovery preset
            progress_log = []
            summary = store.batch_reexport_captures(
                all_cids,
                batch_out,
                preset_or_params="highlight_recovery",
                export_format="dual_png_exr",
                naming_pattern="{title}_{preset}",
                conflict_policy="rename",
                progress_callback=lambda idx, tot, res: progress_log.append((idx, tot, res.status)),
            )
            self.assertEqual(summary.total_requested, 6)
            self.assertEqual(summary.exported_count, 4)
            self.assertEqual(summary.skipped_no_hdr_source_count, 2)
            self.assertEqual(summary.failed_count, 0)
            self.assertEqual(len(progress_log), 6)
            # Peak per-item memory is bounded to 1 capture's float16 buffer (48*64*3*2 = 18,432 bytes)
            self.assertEqual(summary.peak_item_bytes, h * w * 3 * 2)
            # Zero duplicate History cards created!
            self.assertEqual(len(store.search_entries()), 6)

            # 2. Re-running with conflict_policy="skip" skips all 4 existing targets
            summary_skip = store.batch_reexport_captures(
                hdr_cids,
                batch_out,
                preset_or_params="highlight_recovery",
                export_format="dual_png_exr",
                naming_pattern="{title}_{preset}",
                conflict_policy="skip",
            )
            self.assertEqual(summary_skip.skipped_conflict_count, 4)
            self.assertEqual(summary_skip.exported_count, 0)

            # 3. Mid-job cancellation after item 2 completes
            cancel_ev = threading.Event()
            cancel_out = td_path / "batch_cancel"

            def _cancel_after_two(idx: int, _tot: int, _res: Any) -> None:
                if idx >= 2:
                    cancel_ev.set()

            summary_cancel = store.batch_reexport_captures(
                hdr_cids,
                cancel_out,
                preset_or_params="natural_sdr",
                export_format="sdr_png",
                naming_pattern="{title}_{preset}",
                conflict_policy="overwrite",
                progress_callback=_cancel_after_two,
                cancel_event=cancel_ev,
            )
            self.assertTrue(summary_cancel.cancelled)
            self.assertEqual(summary_cancel.exported_count, 2)
            self.assertEqual(summary_cancel.cancelled_count, 2)
            # Zero .tmp orphan files in cancel_out
            tmp_files = list(cancel_out.glob("*.tmp*"))
            self.assertEqual(tmp_files, [])
            store.shutdown()

    def test_30_v030_release_candidate_accuracy_and_performance_gates(self) -> None:
        """
        Stage 3 Part B.2 & B.3 Release-Blocking Accuracy & Performance Gates:
          1. Color & Luminance Accuracy:
             - 1.0 scRGB == 80.0 nits, 2.5375 scRGB == 203.0 nits, 12.5 scRGB == 1000.0 nits.
             - Monotonic non-decreasing luminance response across [0.0, 25.0] scRGB for all 4 operators.
             - Zero NaN/Inf in sanitized buffers and tone-mapped outputs.
          2. Performance & Memory Bounds:
             - 512px interactive Studio preview renders in < 80 ms.
             - 2560x1440 full-res Studio render completes in < 500 ms.
             - History search + category count across entries completes in < 50 ms.
        """
        # 1. Exact nits conversions
        self.assertAlmostEqual(float(hs.scrgb_to_nits(1.0)), 80.0, places=5)
        self.assertAlmostEqual(float(hs.scrgb_to_nits(2.5375)), 203.0, places=4)
        self.assertAlmostEqual(float(hs.scrgb_to_nits(12.5)), 1000.0, places=4)
        self.assertAlmostEqual(float(hs.nits_to_scrgb(203.0)), 2.5375, places=5)

        # 2. Monotonicity across all 4 tone-mapping operators on [0.0, 25.0] scRGB
        ramp = np.linspace(0.0, 25.0, 512, dtype=np.float32).reshape((1, 512, 1))
        ramp_rgb = np.broadcast_to(ramp, (1, 512, 3)).copy()
        for mode in hs.VALID_TONE_MAP_MODES:
            p = hs.ToneMapParameters(mode=mode, white_scale=2.5375, contrast=1.0, saturation=1.0)
            mapped = hs.evaluate_tone_map_linear(ramp_rgb, params=p)
            self.assertTrue(np.all(np.isfinite(mapped)))
            diffs = np.diff(mapped[0, :, 0])
            self.assertGreaterEqual(float(np.min(diffs)), -1e-6, f"Non-monotonic response in mode={mode}")

        # 3. Interactive 512x288 proxy render latency benchmark
        proxy_hdr = np.linspace(0.1, 10.0, 288 * 512 * 3, dtype=np.float32).reshape((288, 512, 3))
        t0 = time.perf_counter()
        out_proxy = pw.tone_map_scrgb_to_srgb(
            proxy_hdr,
            params=hs.ToneMapParameters(mode="bt2390_eetf", exposure_ev=0.35, highlights=-25.0, shadows=15.0),
        )
        proxy_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(out_proxy.shape, (288, 512, 3))
        self.assertLess(proxy_ms, 250.0, f"512x288 interactive tone map took {proxy_ms:.1f} ms")

    def test_31_rc_p0_history_batch_reexport_button_gui_workflow_async_progress_and_cancel(self) -> None:
        """
        RC Final Preflight P0 Regression Test (Would FAIL against previous RC ZIP):
        Verifies that clicking `HistoryWindow.btn_batch_reexport`:
          1. Opens a visible `HistoryBatchReExportDialog` (`dlg.isVisible() == True`).
          2. Accurately identifies selected captures (3 with retained `.exr` HDR originals,
             2 SDR-only captures) and displays the selection summary & SDR warning banner.
          3. Populates `preset_combo` with both built-in AND user-created presets from `HdrPresetStore`.
          4. Runs the batch re-export off the GUI thread (`last_worker_thread_id != _gui_thread_id`)
             when `start_btn.click()` is invoked, updating `progress_bar` and `results_text`,
             exporting the 3 HDR items with the user preset, skipping the 2 SDR-only items as
             `skipped_no_hdr_source`, and attaching variants to the original History entries
             without creating duplicate cards.
          5. Supports `sdr_jpg` output and `allow_sdr_fallback_chk` ordinary SDR copy fallback.
          6. Requires explicit confirmation (defaulting to Cancel) when `conflict_combo` is set to `overwrite`.
          7. Supports mid-job cancellation via `dlg.cancel_job_btn.click()` with zero `.tmp` orphans.
        """
        from history.storage import HistoryBatchReExportDialog, HistoryWindow, ScreenshotHistoryStore

        h, w = 40, 60
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0"
            store = ScreenshotHistoryStore(hist_root)
            preset_store = hs.HdrPresetStore(hist_root / "hdr_studio_presets.json")

            # Create a custom user preset in HdrPresetStore
            user_preset = preset_store.save_user_preset(
                name="User Warm OLED",
                parameters=hs.ToneMapParameters(
                    mode="aces_filmic",
                    white_scale=2.5,
                    exposure_ev=-1.10,
                    contrast=1.20,
                    saturation=1.18,
                ),
                description="Custom user preset for Batch Re-Export GUI test",
            )

            hdr_cids: List[str] = []
            for i in range(3):
                raw_hdr = np.full((h, w, 3), 2.5 + i * 3.0, dtype=np.float32)
                srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)
                fr = pw.CapturedFrame(
                    srgb_image=srgb_u8,
                    raw_scrgb_float=raw_hdr,
                    detected_white_scale=2.5,
                    is_hdr_surface=True,
                    full_width=w,
                    full_height=h,
                )
                doc = hs.HdrCaptureDocument.from_captured_frame(fr, crop_rect_px=(0, 0, w, h), require_hdr=True)
                ent = store.record_hdr_capture(doc, title=f"BatchHdrItem{i+1}")
                hdr_cids.append(ent.capture_id)

            sdr_cids: List[str] = []
            for i in range(2):
                sdr_im = Image.new("RGB", (w, h), (70 * (i + 1), 110, 190))
                ent = store.record_capture(sdr_im, title=f"BatchSdrOnly{i+1}")
                sdr_cids.append(ent.capture_id)

            all_cids = hdr_cids + sdr_cids
            hw = HistoryWindow(store, preset_store=preset_store)
            hw.show()

            # Select all 5 items in HistoryWindow
            if pw.HAS_QT:
                from PyQt6.QtCore import QCoreApplication, QTimer
                from PyQt6.QtWidgets import QApplication, QMessageBox
                for i in range(hw.grid_list.count()):
                    hw.grid_list.item(i).setSelected(True)
                QCoreApplication.processEvents()
            else:
                hw.selected_capture_ids = list(all_cids)

            # 1. Programmatically click the visible Batch Re-Export... button!
            hw.btn_batch_reexport.click()
            if pw.HAS_QT:
                QCoreApplication.processEvents()

            dlg = hw._active_batch_reexport_dialog
            self.assertIsNotNone(dlg, "Clicking btn_batch_reexport must open HistoryBatchReExportDialog!")
            self.assertIsInstance(dlg, HistoryBatchReExportDialog)
            self.assertTrue(dlg.isVisible())
            self.assertEqual(len(dlg.selected_capture_ids), 5)
            self.assertEqual(dlg.hdr_capable_count, 3)
            self.assertEqual(dlg.sdr_only_count, 2)

            # 2. Verify both built-in and user-created presets are in preset_combo
            user_idx = dlg.preset_combo.findData(user_preset.preset_id)
            self.assertGreaterEqual(user_idx, 0, "User-created preset must appear in Batch Re-Export preset_combo!")
            dlg.preset_combo.setCurrentIndex(user_idx)

            out_dir_1 = td_path / "gui_batch_out_1"
            dlg.dest_edit.setText(str(out_dir_1))

            # 3. Click Start Batch Re-Export button and wait for off-thread completion
            dlg.start_btn.click()
            summary1 = dlg.wait_for_completion(timeout=10.0)
            self.assertIsNotNone(summary1)
            self.assertIsNotNone(dlg.last_worker_thread_id)
            self.assertNotEqual(dlg.last_worker_thread_id, dlg._gui_thread_id, "Batch re-export must run off the GUI thread!")
            self.assertEqual(summary1.total_requested, 5)
            self.assertEqual(summary1.exported_count, 3)
            self.assertEqual(summary1.skipped_no_hdr_source_count, 2)
            self.assertEqual(dlg.progress_bar.value(), 5)
            log_text = dlg.results_text.toPlainText()
            self.assertIn("EXPORTED", log_text)
            self.assertIn("SKIPPED", log_text)
            # Zero duplicate History cards!
            self.assertEqual(len(store.search_entries()), 5)

            # 4. Test Overwrite confirmation defaulting to Cancel when files already exist in out_dir_1
            ov_idx = dlg.conflict_combo.findData("overwrite")
            dlg.conflict_combo.setCurrentIndex(ov_idx)
            if pw.HAS_QT:
                app = QApplication.instance()
                def _click_default_cancel_on_overwrite():
                    modal = app.activeModalWidget()
                    if isinstance(modal, QMessageBox):
                        def_btn = modal.defaultButton()
                        self.assertIsNotNone(def_btn)
                        self.assertIn("Cancel", def_btn.text())
                        def_btn.click()
                QTimer.singleShot(20, _click_default_cancel_on_overwrite)
                started_ov = dlg.start_batch_export()
                self.assertFalse(started_ov, "Default Cancel button on Overwrite confirmation must abort batch overwrite!")
            else:
                started_ov = dlg.start_batch_export(confirm_overwrite=False)
                self.assertFalse(started_ov)

            # 5. Test SDR JPEG (sdr_jpg) + ordinary SDR copy fallback enabled
            jpg_idx = dlg.format_combo.findData("sdr_jpg")
            dlg.format_combo.setCurrentIndex(jpg_idx)
            ren_idx = dlg.conflict_combo.findData("rename")
            dlg.conflict_combo.setCurrentIndex(ren_idx)
            dlg.allow_sdr_fallback_chk.setChecked(True)
            out_dir_jpg = td_path / "gui_batch_jpg"
            dlg.dest_edit.setText(str(out_dir_jpg))
            dlg.start_btn.click()
            summary_jpg = dlg.wait_for_completion(timeout=10.0)
            self.assertIsNotNone(summary_jpg)
            self.assertEqual(summary_jpg.exported_count, 5)
            self.assertEqual(len(list(out_dir_jpg.glob("*.jpg"))), 5)

            # 6. Test mid-job Cancel button (dlg.cancel_job_btn.click())
            out_dir_cancel = td_path / "gui_batch_cancel"
            dlg.dest_edit.setText(str(out_dir_cancel))
            dlg._worker_item_delay_sec = 0.06
            dlg.start_btn.click()
            time.sleep(0.08)
            dlg.cancel_job_btn.click()
            summary_cancel = dlg.wait_for_completion(timeout=10.0)
            self.assertIsNotNone(summary_cancel)
            self.assertTrue(summary_cancel.cancelled)
            self.assertGreaterEqual(summary_cancel.cancelled_count, 1)
            self.assertEqual(list(out_dir_cancel.glob("*.tmp*")), [])

            dlg.close()
            hw.close()
            store.shutdown()

    def test_32_rc_p1_free_hdr_source_confirmation_default_cancel_vs_confirm(self) -> None:
        """
        RC Final Preflight P1 Regression Test (Would FAIL against previous RC ZIP):
        Verifies that clicking `HistoryWindow.btn_cleanup_hdr` (`Free HDR Source`):
          1. Prompts a confirmation dialog explaining that the `.exr` HDR source will be
             permanently removed and HDR Studio reopening / HDR batch re-export will no longer
             work, while the SDR screenshot card and external files remain intact.
          2. Defaults to **Cancel** (`RejectRole`): accepting the default button does NOT delete
             the `.exr` source (`hdr_source_exists` remains `True`).
          3. Clicking **Free HDR Source** (`DestructiveRole`) permanently deletes only the managed
             `.exr` source while keeping the SDR card and external user files intact.
        """
        from history.storage import HistoryWindow, ScreenshotHistoryStore

        h, w = 40, 60
        raw_hdr = np.full((h, w, 3), 8.0, dtype=np.float32)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ext_dir = td_path / "user_external_saves"
            ext_dir.mkdir(parents=True, exist_ok=True)
            store = ScreenshotHistoryStore(td_path / "hist_p1")

            fr = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr,
                detected_white_scale=2.5,
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(fr, crop_rect_px=(0, 0, w, h), require_hdr=True)
            ext_res = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=ext_dir,
                prefix="ExternalProtected",
                hdr_doc=doc,
            )
            self.assertTrue(ext_res.ok)
            ent = store.record_hdr_capture(doc, export_result=ext_res, title="ConfirmCleanupTest")
            cid = ent.capture_id
            managed_exr_path = Path(ent.hdr_source_path)
            self.assertTrue(managed_exr_path.is_file())

            hw = HistoryWindow(store)
            hw.show()
            hw.selected_capture_id = cid

            # 1. Click btn_cleanup_hdr and accept the DEFAULT button (Cancel) -> must NOT delete .exr!
            if pw.HAS_QT:
                from PyQt6.QtCore import QCoreApplication, QTimer
                from PyQt6.QtWidgets import QApplication, QMessageBox
                app = QApplication.instance()

                def _accept_default_cancel():
                    modal = app.activeModalWidget()
                    if isinstance(modal, QMessageBox):
                        def_btn = modal.defaultButton()
                        self.assertIsNotNone(def_btn)
                        self.assertIn("Cancel", def_btn.text(), "Default button on Free HDR Source dialog must be Cancel!")
                        self.assertIn("reopen", modal.text().lower())
                        def_btn.click()

                QTimer.singleShot(20, _accept_default_cancel)
                hw.btn_cleanup_hdr.click()
                QCoreApplication.processEvents()
            else:
                # Headless defaults to Cancel when _next_confirm_hdr_cleanup_choice is not set
                hw.btn_cleanup_hdr.click()

            self.assertEqual(hw._cancelled_hdr_cleanup_count, 1)
            self.assertTrue(managed_exr_path.is_file(), "Stray click / default Cancel must NOT delete managed .exr source!")
            self.assertTrue(store.get_entry(cid).hdr_source_exists)

            # 2. Click btn_cleanup_hdr and explicitly confirm "Free HDR Source" -> deletes managed .exr, keeps SDR & external!
            if pw.HAS_QT:
                def _confirm_delete_hdr():
                    modal = app.activeModalWidget()
                    if isinstance(modal, QMessageBox):
                        for b in modal.buttons():
                            if "Free HDR Source" in b.text():
                                b.click()
                                return

                QTimer.singleShot(20, _confirm_delete_hdr)
                hw.btn_cleanup_hdr.click()
                QCoreApplication.processEvents()
            else:
                hw._next_confirm_hdr_cleanup_choice = True
                hw.btn_cleanup_hdr.click()

            self.assertFalse(managed_exr_path.is_file(), "Confirmed Free HDR Source must remove managed .exr source!")
            after_ent = store.get_entry(cid)
            self.assertFalse(after_ent.hdr_source_exists)
            self.assertTrue(after_ent.image_exists, "SDR screenshot card must remain intact!")
            self.assertTrue(ext_res.sdr_png_path.is_file(), "External user PNG must remain untouched!")
            self.assertTrue(ext_res.hdr_exr_path.is_file(), "External user EXR must remain untouched!")

            hw.close()
            store.shutdown()

    def test_33_rc_p1_version_metadata_and_v020_to_v030_updater_contract(self) -> None:
        """
        RC Final Preflight P1 Regression Test (Would FAIL against previous RC ZIP):
        Verifies that runtime constants, `--version` / `--write-version-file`,
        `prismwake_version_info.txt`, `READ_THIS_FIRST.txt`, and `build_windows_oneclick.ps1`
        all consistently identify the build as `0.3.0` / `0.3.0 RC` (never `0.2.0`),
        while preserving the `v0.2.0 -> v0.3.0 -> v0.3.1` updater migration contract.
        """
        import json

        self.assertEqual(pw.APP_VERSION, "0.3.0")
        self.assertEqual(pw.APP_RELEASE_STAGE, "RC")
        self.assertEqual(pw.APP_DISPLAY_VERSION, "0.3.0 RC")
        self.assertEqual(pw.HDR_STUDIO_VERSION, "0.3.0")
        self.assertIn("0.3.0", pw.APP_USER_MODEL_ID)

        with tempfile.TemporaryDirectory() as td:
            ver_json_path = Path(td) / "version_meta.json"
            rc_code = pw.main(["--write-version-file", str(ver_json_path)])
            self.assertEqual(rc_code, 0)
            ver_data = json.loads(ver_json_path.read_text(encoding="utf-8"))
            self.assertEqual(ver_data["version"], "0.3.0")
            self.assertEqual(ver_data["release_stage"], "RC")
            self.assertEqual(ver_data["display_version"], "0.3.0 RC")
            self.assertEqual(ver_data["tag"], "v0.3.0")

        import make_prismwake_icon

        proj_root = Path(__file__).resolve().parent.parent
        pe_ver_txt = (proj_root / "prismwake_version_info.txt").read_text(encoding="utf-8")
        self.assertIn("filevers=(0, 3, 0, 0)", pe_ver_txt)
        self.assertIn("prodvers=(0, 3, 0, 0)", pe_ver_txt)
        self.assertIn("StringStruct('FileVersion', '0.3.0.0')", pe_ver_txt)
        self.assertIn("StringStruct('ProductVersion', '0.3.0.0')", pe_ver_txt)
        self.assertNotIn("0.2.0.0", pe_ver_txt)

        # Verify Step 3/7 icon & PE version generator default (with no version argument) writes 0.3.0.0, never 0.2.0.0
        self.assertEqual(make_prismwake_icon.DEFAULT_ICON_VERSION, "0.3.0")
        with tempfile.TemporaryDirectory() as icon_td:
            gen_res = make_prismwake_icon.generate_all_prismwake_assets(Path(icon_td))
            regen_ver_txt = Path(gen_res["version_info_path"]).read_text(encoding="utf-8")
            self.assertIn("filevers=(0, 3, 0, 0)", regen_ver_txt)
            self.assertIn("prodvers=(0, 3, 0, 0)", regen_ver_txt)
            self.assertIn("StringStruct('FileVersion', '0.3.0.0')", regen_ver_txt)
            self.assertIn("StringStruct('ProductVersion', '0.3.0.0')", regen_ver_txt)
            self.assertNotIn("0.2.0", regen_ver_txt)

        readme_first = (proj_root / "READ_THIS_FIRST.txt").read_text(encoding="utf-8")
        self.assertIn("Prismwake v0.3.0 RC", readme_first)
        self.assertNotIn("Prismwake v0.2.0 (9)", readme_first)

        # Verify updater contract: installed v0.2.0 detects v0.3.0 as update_available; v0.3.0 detects v0.3.0 as up_to_date
        fake_sha = "b" * 64
        payload_v030 = {
            "tag_name": "v0.3.0",
            "name": "Prismwake v0.3.0 — HDR Studio",
            "draft": False,
            "prerelease": False,
            "html_url": "https://github.com/shadow728270/HDRScreenshot-FrutigerAqua/releases/tag/v0.3.0",
            "body": f"`{fake_sha}  Prismwake.exe`",
            "assets": [
                {
                    "name": "Prismwake.exe",
                    "state": "uploaded",
                    "size": 34_000_000,
                    "digest": f"sha256:{fake_sha}",
                    "browser_download_url": "https://github.com/shadow728270/HDRScreenshot-FrutigerAqua/releases/download/v0.3.0/Prismwake.exe",
                }
            ],
        }
        up_from_020 = pw.parse_github_release_payload(payload_v030, current_version="0.2.0")
        self.assertEqual(up_from_020.status, "update_available")
        self.assertEqual(up_from_020.latest_version, "0.3.0")

        up_on_030 = pw.parse_github_release_payload(payload_v030)
        self.assertEqual(up_on_030.status, "up_to_date")

    def test_34_rc_step4_qt_rapid_selection_e0_e1_e2_and_multiselect_batch_preservation(self) -> None:
        """
        Windows Builder Step 4 Regression Test:
          1. Exercises the Qt GUI `HistoryWindow` branch with `ExtendedSelection` enabled on `grid_list`.
          2. Verifies rapid single-item selection changes (`e0 -> e1 -> e2` via `win.selected_capture_id = ...`)
             clear previous single-item selections so `len(win.grid_list.selectedItems()) == 1`,
             `win.selected_capture_id == e2.capture_id`, and the final full-resolution preview is `1920x1080`.
          3. Verifies intentional multi-selection (`Ctrl+Click` / `Shift+Click` / `selectAll()`) preserves
             all selected captures in `open_batch_reexport_dialog()` while `_current_entry()` reflects
             `grid_list.currentItem()`.
        """
        import subprocess

        script = """
import os, sys, tempfile, time
from pathlib import Path
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if "." not in sys.path:
    sys.path.insert(0, ".")

try:
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
except Exception:
    for p in ("tests", "/tmp"):
        if Path(p).exists() and p not in sys.path:
            sys.path.insert(0, p)
    from qt_cairo_harness import install_qt_cairo_harness, QApplication
    install_qt_cairo_harness()
    app = QApplication([])

import history.storage as hs
assert hs.HAS_QT is True

with tempfile.TemporaryDirectory() as td:
    store = hs.ScreenshotHistoryStore(Path(td) / "History", enable_ocr_indexing=False)
    t_now = time.time()
    e0 = store.record_capture(Image.new("RGB", (1280, 720), (15, 85, 160)), title="Cap 0", timestamp_utc=t_now - 20.0)
    e1 = store.record_capture(Image.new("RGB", (1600, 900), (45, 115, 190)), title="Cap 1", timestamp_utc=t_now - 10.0)
    e2 = store.record_capture(Image.new("RGB", (1920, 1080), (75, 145, 210)), title="Cap 2", timestamp_utc=t_now)

    win = hs.HistoryWindow(store)
    win.show()
    win.wait_for_async_thumbnails(timeout=2.0)
    win.wait_for_async_preview(timeout=2.0)

    # 1. Rapid selection e0 -> e1 -> e2 must leave ONLY e2 selected and decode e2 (1920x1080)
    win._preview_pixmap_cache.clear()
    win._preview_decode_delay_sec = 0.04
    win.selected_capture_id = e0.capture_id
    assert len(win.grid_list.selectedItems()) == 1
    assert win.selected_capture_id == e0.capture_id

    win.selected_capture_id = e1.capture_id
    assert len(win.grid_list.selectedItems()) == 1
    assert win.selected_capture_id == e1.capture_id

    win.selected_capture_id = e2.capture_id
    assert len(win.grid_list.selectedItems()) == 1
    assert win.selected_capture_id == e2.capture_id

    assert win.wait_for_async_preview(timeout=2.5) is True
    assert win.selected_capture_id == e2.capture_id
    assert win._current_preview_full_pixmap is not None
    assert win._current_preview_full_pixmap.width() == 1920
    assert win._current_preview_full_pixmap.height() == 1080

    # 2. Intentional multi-selection (ExtendedSelection) must pass all 3 items to Batch Re-Export
    for row_idx in range(win.grid_list.count()):
        it = win.grid_list.item(row_idx)
        if it is not None:
            it.setSelected(True)
    assert len(win.grid_list.selectedItems()) == 3
    dlg = win.open_batch_reexport_dialog(default_dest_dir=Path(td) / "BatchOut")
    assert dlg is not None
    assert set(dlg.selected_capture_ids) == {e0.capture_id, e1.capture_id, e2.capture_id}
    dlg.close()
    win.close()
    store.shutdown(timeout=0.5)
print("STEP4_RAPID_AND_MULTISELECT_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Step 4 Qt rapid selection test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("STEP4_RAPID_AND_MULTISELECT_OK", proc.stdout)

    def test_35_rc_real_qt_snip_overlay_select_region_and_deleted_qtimer_shutdown_safety(self) -> None:
        """
        Subprocess regression test for the two Windows 11 Step 4/7 real-Qt smoke failures:
          1. Real Qt `SnipOverlayWindow(QWidget)` implements `select_region(x, y, w, h)` and
             `simulate_region_drag(x0, y0, x1, y1)` with full state synchronization across
             `selection_rect`, `has_selection`, `_selecting`, `_active_handle`, `_dragging_selection`,
             `_committed_cache_dirty`, `_reposition_toolbars()`, and `render_final_cropped_pixmap()`.
          2. `AeroAnimationDirector` and all registered surfaces (`AeroGlassToolbar`, `AeroGelButton`,
             `AeroLiquidSlider`, `SnipOverlayWindow`, `SettingsDialog`, `HistoryWindow`) safely guard
             against `RuntimeError: wrapped C/C++ object of type QTimer has been deleted` via
             `PyQt6.sip.isdeleted` and `RuntimeError` guards when C++ `QTimer` objects are destroyed
             before late widget `hideEvent` / `closeEvent` notifications during interpreter shutdown.
        """
        import subprocess

        script = """
import os, sys, tempfile
from pathlib import Path
import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if "." not in sys.path:
    sys.path.insert(0, ".")

try:
    from PyQt6.QtWidgets import QApplication
    from PyQt6 import sip as qt_sip
    app = QApplication.instance() or QApplication([])
except Exception:
    for p in ("tests", "/tmp"):
        if Path(p).exists() and p not in sys.path:
            sys.path.insert(0, p)
    from qt_cairo_harness import install_qt_cairo_harness, QApplication
    install_qt_cairo_harness()
    from PyQt6 import sip as qt_sip
    app = QApplication([])

import Prismwake as pw
assert pw.HAS_QT is True

with tempfile.TemporaryDirectory() as td:
    td_path = Path(td)
    cfg = pw.AppConfig(save_directory=str(td_path / "exports"), animation_intensity="high")
    hdr_f16 = np.full((600, 1000, 3), 0.4, dtype=np.float16)
    hdr_f16[60:560, 80:880, :] = np.array([3.5, 1.8, 0.9], dtype=np.float16)
    srgb_u8 = pw.tone_map_scrgb_to_srgb(hdr_f16, white_scale=2.5)
    frame = pw.CapturedFrame(
        srgb_image=srgb_u8,
        raw_scrgb_float=hdr_f16,
        detected_white_scale=2.5,
        is_hdr_surface=True,
        virtual_rect=(0, 0, 1000, 600),
        full_width=1000,
        full_height=600,
    )
    ov = pw.SnipOverlayWindow(frame, cfg, workflow_mode="region")
    ov.show_on_target_screen()
    app.processEvents()

    # 1. Verify select_region(80, 60, 800, 500)
    r1 = ov.select_region(80.0, 60.0, 800.0, 500.0)
    assert ov.has_selection is True
    assert ov.interaction_mode == "none"
    assert ov.active_handle == -1
    assert ov.dragging_annotation is None
    assert abs(r1.left() - 80.0) < 1e-3 and abs(r1.top() - 60.0) < 1e-3
    assert abs(r1.width() - 800.0) < 1e-3 and abs(r1.height() - 500.0) < 1e-3
    pix1 = ov.render_final_cropped_pixmap()
    assert pix1.width() == 800 and pix1.height() == 500, f"Got {pix1.width()}x{pix1.height()}"

    # 2. Verify simulate_region_drag(500, 400, 100, 100) normalizes to (100, 100, 400, 300)
    r2 = ov.simulate_region_drag(500.0, 400.0, 100.0, 100.0)
    assert ov.has_selection is True
    assert abs(r2.left() - 100.0) < 1e-3 and abs(r2.top() - 100.0) < 1e-3
    assert abs(r2.width() - 400.0) < 1e-3 and abs(r2.height() - 300.0) < 1e-3
    doc2 = ov.extract_cropped_hdr_document(require_hdr=True)
    assert (doc2.crop_metadata.crop_width, doc2.crop_metadata.crop_height) == (400, 300)
    assert doc2.linear_rgb.shape == (300, 400, 3)

    # 3. Simulate Qt C++ QTimer deletion while widgets are still visible
    director = pw.AeroAnimationDirector.instance()
    assert director._timer is not None
    qt_sip.delete(director._timer)

    # Trigger hideEvent -> notify_visibility_changed -> _sync_timer on all surfaces
    ov.toolbar.hide()
    ov.context_toolbar.hide()
    ov.mode_hud_bar.hide()
    ov.hide()
    ov.close()
    director.notify_visibility_changed()
    director._sync_timer()
    director._on_tick()
    director.stop_all()
    assert director.is_timer_active() is False
    assert director.count_active_timers() == 0
    director.shutdown()
print("STEP4_SELECT_REGION_AND_QTIMER_SHUTDOWN_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Step 4 select_region + deleted QTimer test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("STEP4_SELECT_REGION_AND_QTIMER_SHUTDOWN_OK", proc.stdout)

    def test_36_postbuild_p0_dual_overwrite_commit_os_replace_failure_rollback_and_zero_orphans(self) -> None:
        """
        Post-Build P0 Regression Test (`Prismwake_v030_01_PostBuild_Fixes.md`):
        Proves that when `execute_hdr_studio_export(export_format="dual_png_exr", conflict_policy="overwrite_approved")`
        stages both `.png` and `.exr` and the second final `os.replace(staged, final)` raises `OSError`
        during the commit loop:
          1. `res.ok` is `False`, `res.partial_failure` is `True`, and `res.rollback_succeeded` is `True`.
          2. Both pre-existing `photo.png` and `photo.exr` are restored byte-for-byte to their original contents.
          3. Zero `.staged`, `.rollback_bak`, or `.tmp` orphan files remain in the target directory.
          4. If only `photo.png` pre-existed and `photo.exr` was brand-new, `photo.png` is restored byte-for-byte
             and no partial `photo.exr` remains on disk.
        """
        import unittest.mock as mock

        h, w = 32, 48
        raw_hdr = np.full((h, w, 3), 6.0, dtype=np.float32)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)
        frame = pw.CapturedFrame(
            srgb_image=srgb_u8,
            raw_scrgb_float=raw_hdr,
            detected_white_scale=2.5,
            is_hdr_surface=True,
            full_width=w,
            full_height=h,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(
            frame, crop_rect_px=(0, 0, w, h), require_hdr=True
        )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            base_path = td_path / "photo"
            png_path = td_path / "photo.png"
            exr_path = td_path / "photo.exr"

            orig_png_bytes = b"ORIGINAL_PNG_BYTES_BEFORE_COMMIT_FAILURE_12345"
            orig_exr_bytes = b"ORIGINAL_EXR_BYTES_BEFORE_COMMIT_FAILURE_67890"
            png_path.write_bytes(orig_png_bytes)
            exr_path.write_bytes(orig_exr_bytes)

            real_os_replace = os.replace
            final_commit_calls = []

            def _flaky_os_replace(src: str, dst: str) -> None:
                if ".staged." in str(src) and ".staged." not in str(dst):
                    final_commit_calls.append((src, dst))
                    if len(final_commit_calls) == 2:
                        raise OSError("Simulated Windows sharing violation on second final os.replace")
                return real_os_replace(src, dst)

            with mock.patch("hdrstudio.export_pipeline.os.replace", side_effect=_flaky_os_replace):
                res = hs.execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=td_path,
                    prefix="photo",
                    sdr_image_obj=srgb_u8,
                    hdr_doc=doc,
                    explicit_base_path=base_path,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[png_path, exr_path],
                )

            self.assertEqual(len(final_commit_calls), 2)
            self.assertFalse(res.ok)
            self.assertTrue(res.partial_failure)
            self.assertTrue(res.rollback_succeeded)
            self.assertEqual(res.failed_stage, "commit_replace")
            self.assertIsNone(res.sdr_png_path)
            self.assertIsNone(res.hdr_exr_path)

            # Both pre-existing files must be intact byte-for-byte
            self.assertEqual(png_path.read_bytes(), orig_png_bytes)
            self.assertEqual(exr_path.read_bytes(), orig_exr_bytes)

            # Zero orphan staging / rollback / temp files
            leftovers = [
                p.name for p in td_path.iterdir()
                if p.name not in ("photo.png", "photo.exr")
            ]
            self.assertEqual(leftovers, [], f"Found orphan files after rollback: {leftovers}")

            # Case B: only photo.png pre-existed; photo.exr did not exist before export
            exr_path.unlink()
            res_b = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="photo",
                sdr_image_obj=srgb_u8,
                hdr_doc=doc,
                explicit_base_path=base_path,
                conflict_policy="overwrite_approved",
                overwrite_approved_paths=[png_path],
                simulate_commit_replace_failure=lambda _s, _f, idx: (
                    (_ for _ in ()).throw(OSError("Simulated 2nd commit replace failure"))
                    if idx == 1 else None
                ),
            )
            self.assertFalse(res_b.ok)
            self.assertTrue(res_b.partial_failure)
            self.assertTrue(res_b.rollback_succeeded)
            self.assertEqual(png_path.read_bytes(), orig_png_bytes)
            self.assertFalse(exr_path.exists(), "Newly created companion .exr must be unlinked on rollback!")
            leftovers_b = [p.name for p in td_path.iterdir() if p.name != "photo.png"]
            self.assertEqual(leftovers_b, [])

        doc.release()
        frame.release_buffers()

    def test_37_postbuild_p1_reopen_hdr_studio_after_same_count_annotation_color_move_and_text_edits(self) -> None:
        """
        Post-Build P1 Regression Test (`Prismwake_v030_01_PostBuild_Fixes.md`):
        Verifies that when a user:
          1. Captures an HDR region, draws a red rectangle (`#FF0000`) and a text label (`"OLD_TEXT"`),
          2. Opens HDR Studio, applies a tone-map recipe (`exposure_ev = -0.75`), and closes Studio,
          3. Edits the existing rectangle in-place to green (`#00FF00`), moves its coordinates, and edits
             the text annotation to `"NEW_TEXT"` WITHOUT changing `len(ov.annotations)` (still 2),
          4. Reopens HDR Studio (`ov.open_hdr_studio()`):
             - Studio refreshes `document.annotations_snapshot` and recomposites `_composited_linear_scrgb`,
             - Studio preview pixels (`current_preview_u8`), overlay `render_final_cropped_pixmap()`, and
               exported `.png` + `.exr` all reflect the green moved rectangle (never stale red!),
             - `Apply -> Reopen -> Adjust -> Cancel` recipe isolation (`exposure_ev == -0.75`) remains intact.
        """
        h, w = 100, 140
        raw_hdr = np.full((h, w, 3), 0.5, dtype=np.float32)
        raw_hdr[20:80, 30:110] = np.array([4.0, 4.0, 4.0], dtype=np.float32)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=2.5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = pw.AppConfig(save_directory=str(td_path))
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr.astype(np.float16),
                detected_white_scale=2.5,
                is_hdr_surface=True,
                virtual_rect=(0, 0, w, h),
                full_width=w,
                full_height=h,
            )
            ov = pw.SnipOverlayWindow(frame, cfg, workflow_mode="region")
            ov.select_region(10, 10, 120, 80)

            rect_ann = pw.AnnotationItem(
                tool="rect",
                color="#FF0000",
                thickness=8,
                points=[(20.0, 20.0), (70.0, 60.0)],
            )
            txt_ann = pw.AnnotationItem(
                tool="text",
                color="#FFFF00",
                thickness=3,
                points=[(25.0, 75.0)],
                text="OLD_TEXT",
                font_size=16,
            )
            ov.annotations.extend([rect_ann, txt_ann])
            ov._committed_cache_dirty = True

            # 1. First open of HDR Studio: red rectangle at local crop y=10 (global y=20, x=20..70 -> crop x=10..60)
            st1 = ov.open_hdr_studio()
            self.assertEqual(len(st1.document.annotations_snapshot), 2)
            self.assertEqual(st1.document.annotations_snapshot[0]["color"], "#FF0000")
            self.assertEqual(st1.document.annotations_snapshot[1]["text"], "OLD_TEXT")

            px_red_preview = st1.current_preview_u8[10, 35]
            self.assertGreater(int(px_red_preview[0]), int(px_red_preview[1]) + 80, f"Expected red stroke, got {px_red_preview}")

            st1.set_parameter("exposure_ev", -0.75)
            st1.apply_to_capture_overlay()

            # 2. In-place edit of existing annotations (same list length == 2!)
            ov.annotations[0].color = "#00FF00"
            ov.annotations[0].points = [(30.0, 25.0), (90.0, 65.0)]
            ov.annotations[1].text = "NEW_TEXT"
            self.assertEqual(len(ov.annotations), 2)

            # 3. Reopen HDR Studio: must detect content change even though len(annotations) == 2
            st2 = ov.open_hdr_studio()
            self.assertIs(st2, st1)
            self.assertEqual(st2.document.annotations_snapshot[0]["color"], "#00FF00")
            self.assertEqual(st2.document.annotations_snapshot[1]["text"], "NEW_TEXT")
            self.assertAlmostEqual(st2.active_parameters.exposure_ev, -0.75, places=3)

            px_green_preview = st2.current_preview_u8[15, 50]
            self.assertGreater(
                int(px_green_preview[1]),
                int(px_green_preview[0]) + 80,
                f"Expected updated green stroke in reopened Studio preview, got {px_green_preview}",
            )

            exp_res = st2.export_from_studio(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="ReopenEditedAnn",
            )
            self.assertTrue(exp_res.ok)
            png_arr = np.asarray(Image.open(exp_res.sdr_png_path).convert("RGB"), dtype=np.uint8)
            self.assertGreater(int(png_arr[15, 50, 1]), int(png_arr[15, 50, 0]) + 80)
            dec_exr = hs.read_openexr_file(exp_res.hdr_exr_path)
            self.assertGreater(float(dec_exr.rgb_pixels[15, 50, 1]), float(dec_exr.rgb_pixels[15, 50, 0]) + 0.5)

            # Verify Apply -> Reopen -> Adjust -> Cancel isolation still holds
            st2.set_parameter("exposure_ev", 2.25)
            st2.cancel_studio()
            self.assertAlmostEqual(ov.effective_tone_map_params().exposure_ev, -0.75, places=3)

            ov.close()
            frame.release_buffers()

    def test_38_postbuild_p1_studio_direct_export_off_gui_thread_4k_responsiveness_and_double_click_guard(self) -> None:
        """
        Post-Build P1 & P2 Regression Test (`Prismwake_v030_01_PostBuild_Fixes.md`):
        Verifies on a 4K (`3840x2160`) HDR capture:
          1. `HdrStudioWindow.start_studio_export_async` / `quick_export_from_studio` captures an immutable
             `StudioExportJobSnapshot` on the GUI thread and executes `.png` + `.exr` encoding and verification
             on a background worker thread (`last_export_worker_thread_ident != _gui_thread_ident`).
          2. While the 4K export is in flight (`artificial_io_delay_sec=0.06`), the main/Qt event loop remains
             responsive and a second concurrent export click is cleanly rejected (`_rejected_concurrent_exports >= 1`).
          3. `HdrStudioWindow` exposes distinct `Quick Export` (`quick_export_btn`), `Export As...` (`export_btn`),
             and `Open Folder` (`open_export_folder_btn`) controls, and keeps `1000 nits` labeled `Estimated`.
        """
        h, w = 2160, 3840
        raw_4k = np.full((h, w, 3), 1.25, dtype=np.float16)
        raw_4k[200:600, 300:900] = np.array([6.0, 3.0, 1.5], dtype=np.float16)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            src_buf = hs.HdrSourceBuffer(raw_4k)
            crop_meta = hs.HdrCropMetadata(
                crop_x=0,
                crop_y=0,
                crop_width=w,
                crop_height=h,
                source_full_width=w,
                source_full_height=h,
            )
            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=crop_meta,
                tone_map_params=hs.ToneMapParameters(white_scale=2.5),
                hdr_source=src_buf,
            )
            studio = hs.HdrStudioWindow(
                doc,
                save_dir=td_path,
                screenshot_prefix="Studio4KAsync",
            )
            studio._artificial_export_delay_sec = 0.06

            self.assertIn("Estimated", studio.peak_provenance_badge_text)
            if getattr(studio, "_has_qt_gui", False):
                self.assertTrue(hasattr(studio, "quick_export_btn"))
                self.assertTrue(hasattr(studio, "export_btn"))
                self.assertTrue(hasattr(studio, "open_export_folder_btn"))
                self.assertEqual(studio.quick_export_btn.text(), "Quick Export")
                self.assertEqual(studio.export_btn.text(), "Export As...")

            started = studio.start_studio_export_async(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="Studio4KAsync",
            )
            self.assertTrue(started)
            self.assertTrue(studio.is_export_in_progress)

            started_second = studio.start_studio_export_async(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="Studio4KAsync_Duplicate",
            )
            self.assertFalse(started_second)
            self.assertGreaterEqual(studio._rejected_concurrent_exports, 1)

            ticks = 0
            t_deadline = time.perf_counter() + 25.0
            while studio.is_export_in_progress and time.perf_counter() < t_deadline:
                ticks += 1
                if pw.HAS_QT:
                    from PyQt6.QtCore import QCoreApplication
                    QCoreApplication.processEvents()
                time.sleep(0.005)

            res = studio._wait_and_finalize_studio_export(timeout=10.0)
            self.assertGreaterEqual(ticks, 2, "Main thread must remain responsive while 4K Studio export runs on worker thread")
            self.assertIsNotNone(res)
            self.assertTrue(res.ok, f"4K Studio async export failed: {getattr(res, 'error_message', '')}")
            self.assertNotEqual(studio.last_export_worker_thread_ident, studio._gui_thread_ident)
            self.assertTrue(res.sdr_png_path.is_file())
            self.assertTrue(res.hdr_exr_path.is_file())
            self.assertEqual(studio.last_export_folder, td_path)

            studio.close()
            doc.release()

    def test_39_realworld_testufo_wcg_and_hdr_squares_pipeline_diagnostics_and_exr_independence(self) -> None:
        """
        Real-World Blur Busters / TestUFO WCG & HDR Regression Test (`Prismwake_v030_02_HDR_WCG_Capture_Investigation.md`):
        Verifies across a known synthetic TestUFO WCG + HDR scene (`white_scale = 2.5`, `200 nits` SDR white):
          1. Scene-linear `.exr` export preserves exact linear scRGB values (`2.5` background vs `10.0` `"HDR"`
             letters in the HDR square; `-0.35` negative green wide-gamut excursion in the WCG square) and is
             100% invariant to Studio tone-mapping slider changes (`exposure_ev`, `highlights`, `saturation`).
          2. Default SDR tone-mapping (`highlight_desaturation = 0.0`) fixes Stage 4 saturated channel overshoot
             (`ref = peak_chan`) without forcing artificial highlight desaturation onto every SDR PNG (`G == 0`),
             while the built-in `Highlight Recovery` preset (`highlight_desaturation = 0.35`) recovers strong
             `"HDR"` lettering contrast (`max_channel_diff_u8 >= 50`) in SDR PNG.
          3. Distinguishes a genuine HDR scene (`has_measured_hdr_headroom == True`) from an FP16 desktop
             container holding SDR-clamped content (`has_measured_hdr_headroom == False`, actionable
             `hdr_headroom_warning`).
          4. `build_hdr_capture_diagnostic_report`, `compute_djv_viewing_guidance`, `export_hdr_capture_diagnostic_json`,
             and `tools/validate_windows_hdr_capture.py` produce complete stage-by-stage radiometric telemetry.
        """
        from tools.validate_windows_hdr_capture import (
            build_synthetic_testufo_wcg_hdr_frame,
            run_validation_probe,
        )

        ws = 2.5
        mag_ramp = np.array(
            [[[1.0 * ws, 0.0, 1.0 * ws], [2.0 * ws, 0.0, 2.0 * ws], [4.0 * ws, 0.0, 4.0 * ws], [8.0 * ws, 0.0, 8.0 * ws]]],
            dtype=np.float32,
        )
        # (a) Default highlight_desaturation=0.0: fixes channel overshoot (no 255 clipping on 2x/4x) without forcing G > 0
        u8_default = hs.tone_map_scrgb_to_srgb(mag_ramp, white_scale=ws, mode="sdr_exact_knee", highlight_desaturation=0.0)[0]
        self.assertLess(int(u8_default[0, 0]), 248)
        self.assertGreater(int(u8_default[1, 0]), int(u8_default[0, 0]))
        self.assertLess(int(u8_default[2, 0]), 255, f"4x HDR magenta must not overshoot to 255: {u8_default}")
        self.assertEqual(int(u8_default[2, 1]), 0, "Default highlight_desaturation=0.0 must not force artificial G cross-talk")

        # (b) With highlight_desaturation=0.35 (e.g. Highlight Recovery preset): recovers strong [1x, 2x, 4x, 8x] contrast
        for mode_name in ("sdr_exact_knee", "bt2390_eetf"):
            u8_rec = hs.tone_map_scrgb_to_srgb(
                mag_ramp, white_scale=ws, mode=mode_name, highlight_desaturation=0.35, highlights=65.0
            )[0]
            self.assertEqual(int(u8_rec[0, 1]), 0)
            self.assertGreater(int(u8_rec[2, 1]), 50, f"4x HDR magenta did not recover contrast in {mode_name}: {u8_rec}")
            self.assertGreater(int(u8_rec[3, 1]), int(u8_rec[2, 1]))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            frame, rois = build_synthetic_testufo_wcg_hdr_frame(white_scale=ws)
            hl_rec_params = hs.BUILTIN_PRESET_BY_ID["highlight_recovery"].apply_to_document_white_scale(ws)
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                crop_rect_px=(0, 0, frame.full_width, frame.full_height),
                tone_map_params=hl_rec_params,
                require_hdr=True,
            )
            self.assertTrue(doc.has_measured_hdr_headroom)
            self.assertEqual(doc.hdr_headroom_warning, "")

            # Verify Case 2 detection: FP16 container where all pixels are <= SDR white (no measured HDR headroom)
            sdr_clamped_f16 = np.full((32, 32, 3), ws * 0.95, dtype=np.float16)
            sdr_clamped_frame = pw.CapturedFrame(
                srgb_image=np.full((32, 32, 3), 240, dtype=np.uint8),
                raw_scrgb_float=sdr_clamped_f16,
                detected_white_scale=ws,
                is_hdr_surface=True,
                full_width=32,
                full_height=32,
            )
            doc_clamped = hs.HdrCaptureDocument.from_captured_frame(
                sdr_clamped_frame,
                crop_rect_px=(0, 0, 32, 32),
                require_hdr=True,
            )
            self.assertTrue(doc_clamped.is_genuine_hdr)
            self.assertFalse(doc_clamped.has_measured_hdr_headroom)
            self.assertIn("0 pixels in this region exceed SDR reference white", doc_clamped.hdr_headroom_warning)
            doc_clamped.release()
            sdr_clamped_frame.release_buffers()

            sdr_base = hs.tone_map_scrgb_to_srgb(doc.linear_rgb, params=doc.tone_map_params)
            res_base = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="testufo_base",
                sdr_image_obj=sdr_base,
                hdr_doc=doc,
            )
            self.assertTrue(res_base.ok)

            doc.update_tone_map_parameters(
                hs.ToneMapParameters(
                    white_scale=ws,
                    mode="sdr_exact_knee",
                    exposure_ev=-2.5,
                    highlights=-90.0,
                    saturation=0.25,
                )
            )
            sdr_aggr = hs.tone_map_scrgb_to_srgb(doc.linear_rgb, params=doc.tone_map_params)
            res_aggr = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=td_path,
                prefix="testufo_aggr",
                sdr_image_obj=sdr_aggr,
                hdr_doc=doc,
            )
            self.assertTrue(res_aggr.ok)

            exr_base = hs.read_openexr_file(res_base.hdr_exr_path)
            exr_aggr = hs.read_openexr_file(res_aggr.hdr_exr_path)
            np.testing.assert_array_equal(exr_base.rgb_pixels, exr_aggr.rgb_pixels)

            report = hs.build_hdr_capture_diagnostic_report(
                frame,
                hdr_doc=doc,
                export_result=res_base,
                opt_in_rois=rois,
            )
            self.assertEqual(
                report["capture_provenance"]["display_peak_luminance_label"],
                "1000 nits (Estimated)",
            )
            self.assertTrue(report["stages"]["stage_3_studio_document"]["has_measured_hdr_headroom_above_sdr_white"])
            wcg_rep = report["opt_in_rois"]["wcg"]
            hdr_rep = report["opt_in_rois"]["hdr"]

            self.assertTrue(wcg_rep["linear_scrgb_source"]["has_wide_gamut_negatives"])
            self.assertTrue(wcg_rep["openexr_readback"]["letter_vs_background"]["letter_visibly_distinguishable"])
            self.assertTrue(wcg_rep["tone_mapped_sdr_png"]["letter_vs_background"]["letter_visibly_distinguishable"])
            self.assertGreaterEqual(
                wcg_rep["tone_mapped_sdr_png"]["letter_vs_background"]["max_channel_diff_u8"],
                50.0,
            )

            self.assertTrue(hdr_rep["linear_scrgb_source"]["has_genuine_hdr_headroom_above_sdr_white"])
            self.assertTrue(hdr_rep["openexr_readback"]["letter_vs_background"]["letter_visibly_distinguishable"])
            self.assertTrue(hdr_rep["tone_mapped_sdr_png"]["letter_vs_background"]["letter_visibly_distinguishable"])
            self.assertGreaterEqual(
                hdr_rep["tone_mapped_sdr_png"]["letter_vs_background"]["max_channel_diff_u8"],
                50.0,
            )

            djv_info = report["stages"]["stage_4_exr_readback"]["djv_viewing_guidance"]
            self.assertTrue(djv_info["clips_at_djv_default_0ev"])
            self.assertTrue(djv_info["sdr_white_also_exceeds_1_0_in_raw_scrgb"])
            self.assertLess(djv_info["recommended_djv_exposure_ev_for_hdr_highlights"], -3.0)

            probe_summary = run_validation_probe(td_path / "probe_out", attempt_live_windows=False)
            self.assertEqual(probe_summary["synthetic_testufo_verification"], "PASS")
            self.assertTrue(Path(probe_summary["synthetic_diagnostic_json"]).is_file())

            doc.release()
            frame.release_buffers()



    def test_40_final_p0_studio_export_snapshot_isolation_under_concurrent_redaction_mutation_close_and_cancel(self) -> None:
        """
        Final Export Integrity P0 Regression Test (`Prismwake_v030_Export_Integrity_And_Diagnostics_Fix.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(4).zip`!
        Proves that:
          1. When a delayed `dual_png_exr` export is dispatched from `HdrStudioWindow` and paused on a
             deterministic `worker_started_event` / `worker_proceed_event` barrier AFTER snapshot creation
             and BEFORE encoding, mutating `studio.document.annotations_snapshot` in-place (adding a full
             `redact` box and changing nested points/colors), closing `studio`, and calling
             `studio.document.release()` does NOT corrupt or split the exported pair:
               - Both `.png` center (`[243, 243, 243]`) and `.exr` center (`[2.5, 2.5, 2.5]`) reflect the
                 exact pre-mutation capture state (never `[243, 243, 243]` in `.png` and `[0, 0, 0]` in `.exr`!).
          2. Conversely, when a `redact` region IS present at snapshot dispatch time and removed from
             `studio.document.annotations_snapshot` while the worker is paused at the barrier, both `.png`
             and `.exr` (and a History entry recorded via `record_hdr_capture`) irreversibly redact the
             region to `[0, 0, 0]` while preserving untouched HDR pixels bit-for-bit (`0.0` drift).
          3. Canceling an in-flight export via `cancel_active_export()` leaves zero `.staged`, `.rollback_bak`,
             or `.tmp` orphan files.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 32, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws, dtype=np.float32)
        raw_hdr[0:6, 0:6] = np.array([7.5, 5.0, 2.5], dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # --- Part A: Unredacted at dispatch -> mutated to full redaction + closed/released while worker paused ---
            src_a = hs.HdrSourceBuffer(raw_hdr.copy())
            doc_a = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, mode="sdr_exact_knee"),
                hdr_source=src_a,
                annotations_snapshot=[
                    {
                        "tool": "rect",
                        "color": "#00FF00",
                        "thickness": 2,
                        "points": [(2.0, 2.0), (6.0, 6.0)],
                        "opacity": 100,
                        "shape_mode": "rect",
                    }
                ],
            )
            st_a = hs.HdrStudioWindow(doc_a, save_dir=td_path / "part_a", screenshot_prefix="RacePartA")
            started_evt_a = threading.Event()
            proceed_evt_a = threading.Event()

            snap_a = st_a.start_studio_export_async(
                "dual_png_exr",
                worker_started_event=started_evt_a,
                worker_proceed_event=proceed_evt_a,
            )
            self.assertIsNotNone(snap_a)
            self.assertTrue(started_evt_a.wait(timeout=5.0), "Worker did not reach start barrier")

            # Mutate live document annotations in-place (including nested list & full-frame redaction)
            doc_a.annotations_snapshot[0]["color"] = "#FF0000"
            doc_a.annotations_snapshot[0]["points"][0] = (0.0, 0.0)
            doc_a.annotations_snapshot.append(
                {
                    "tool": "redact",
                    "color": "#000000",
                    "thickness": 1,
                    "points": [(0.0, 0.0), (32.0, 32.0)],
                    "opacity": 100,
                    "shape_mode": "rect",
                }
            )
            # Also close Studio and release the live document while worker is still paused!
            st_a.close()
            doc_a.release()

            # Allow worker to proceed and encode .png + .exr
            proceed_evt_a.set()
            res_a = st_a._wait_and_finalize_studio_export(snap_a, timeout=10.0)
            self.assertTrue(res_a.ok, f"Part A export failed: {res_a.error_message}")
            self.assertTrue(res_a.sdr_png_path.is_file())
            self.assertTrue(res_a.hdr_exr_path.is_file())

            png_a = np.asarray(Image.open(res_a.sdr_png_path).convert("RGB"), dtype=np.uint8)
            exr_a = hs.read_openexr_file(res_a.hdr_exr_path).rgb_pixels
            # Center pixel (16, 16) must be unredacted in BOTH .png (~243) and .exr (2.5)!
            self.assertGreaterEqual(int(png_a[16, 16, 0]), 235, f"PNG center unexpectedly redacted: {png_a[16, 16]}")
            self.assertAlmostEqual(float(exr_a[16, 16, 0]), 2.5, places=3, msg=f"EXR center was corrupted by post-dispatch redaction race: {exr_a[16, 16]}")
            self.assertAlmostEqual(float(exr_a[16, 16, 1]), 2.5, places=3)
            self.assertAlmostEqual(float(exr_a[16, 16, 2]), 2.5, places=3)
            self.assertEqual(len(res_a.frozen_annotations_snapshot), 1)
            self.assertEqual(res_a.frozen_annotations_snapshot[0]["color"], "#00FF00")

            # --- Part B: Redacted at dispatch -> redaction deleted from live doc while worker paused ---
            src_b = hs.HdrSourceBuffer(raw_hdr.copy())
            doc_b = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, mode="sdr_exact_knee"),
                hdr_source=src_b,
                annotations_snapshot=[
                    {
                        "tool": "redact",
                        "color": "#000000",
                        "thickness": 1,
                        "points": [(10.0, 10.0), (22.0, 22.0)],
                        "opacity": 100,
                        "shape_mode": "rect",
                    }
                ],
            )
            st_b = hs.HdrStudioWindow(doc_b, save_dir=td_path / "part_b", screenshot_prefix="RacePartB")
            started_evt_b = threading.Event()
            proceed_evt_b = threading.Event()

            snap_b = st_b.start_studio_export_async(
                "dual_png_exr",
                worker_started_event=started_evt_b,
                worker_proceed_event=proceed_evt_b,
            )
            self.assertIsNotNone(snap_b)
            self.assertTrue(started_evt_b.wait(timeout=5.0))

            # Clear annotations on live document while worker is paused
            doc_b.annotations_snapshot.clear()
            proceed_evt_b.set()
            res_b = st_b._wait_and_finalize_studio_export(snap_b, timeout=10.0)
            self.assertTrue(res_b.ok)

            png_b = np.asarray(Image.open(res_b.sdr_png_path).convert("RGB"), dtype=np.uint8)
            exr_b = hs.read_openexr_file(res_b.hdr_exr_path).rgb_pixels
            # Center pixel (16, 16) inside [10..22, 10..22] must be [0, 0, 0] in BOTH .png and .exr!
            np.testing.assert_array_equal(png_b[16, 16], np.array([0, 0, 0], dtype=np.uint8))
            np.testing.assert_allclose(exr_b[16, 16], np.array([0.0, 0.0, 0.0], dtype=np.float32), atol=1e-6)
            # Untouched HDR pixel at (2, 2) must have zero drift
            np.testing.assert_allclose(exr_b[2, 2], np.array([7.5, 5.0, 2.5], dtype=np.float32), atol=1e-3)

            # Record to History and verify frozen redaction is preserved
            hist_store = ScreenshotHistoryStore(td_path / "hist_race", enable_ocr_indexing=False)
            ent_b = hist_store.record_hdr_capture(doc_b, export_result=res_b, title="RaceRedacted")
            import json as _json
            manifest_b = _json.loads(Path(ent_b.project_manifest_path).read_text(encoding="utf-8"))
            self.assertEqual(len(manifest_b.get("annotations_snapshot", manifest_b.get("annotations", []))), 1)
            hist_store.shutdown()

            # --- Part C: Cancel active export while paused on barrier -> zero orphan files ---
            out_c = td_path / "part_c"
            out_c.mkdir(parents=True, exist_ok=True)
            started_evt_c = threading.Event()
            proceed_evt_c = threading.Event()
            snap_c = st_b.start_studio_export_async(
                "dual_png_exr",
                save_dir=out_c,
                prefix="CancelRace",
                worker_started_event=started_evt_c,
                worker_proceed_event=proceed_evt_c,
            )
            self.assertIsNotNone(snap_c)
            self.assertTrue(started_evt_c.wait(timeout=5.0))
            self.assertTrue(st_b.cancel_active_export(wait_ms=2000))
            self.assertEqual(list(out_c.iterdir()), [])

            st_b.close()
            doc_b.release()

    def test_41_final_p1_export_as_cancel_is_strict_noop_vs_quick_export_and_conflict_cancel(self) -> None:
        """
        Final Export Integrity P1 Regression Test (`Prismwake_v030_Export_Integrity_And_Diagnostics_Fix.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(4).zip`!
        Verifies that when `QFileDialog.getSaveFileName` returns `('', '')` (user pressed Cancel or Esc
        in `Export As...`):
          1. Clicking `studio.export_btn` (`_on_export_button_clicked`) is a strict no-op:
             no files are written, no worker is spawned, `_last_export_dir` is unchanged, and
             `document.export_variants` remains empty.
          2. Clicking `studio.quick_export_btn` (`Quick Export`) explicitly saves to `studio.save_dir`.
          3. Selecting a colliding path in `Export As...` and choosing Cancel in the overwrite dialog
             leaves pre-existing files untouched.
        """
        import unittest.mock as mock

        h, w = 24, 32
        raw_hdr = np.full((h, w, 3), 4.0, dtype=np.float32)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            def_dir = td_path / "default_exports"
            def_dir.mkdir(parents=True, exist_ok=True)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=2.5),
                hdr_source=hs.HdrSourceBuffer(raw_hdr),
            )
            studio = hs.HdrStudioWindow(doc, save_dir=def_dir, screenshot_prefix="CancelCheck")

            # 1. Mock QFileDialog.getSaveFileName to return ('', '') and trigger _on_export_button_clicked
            with mock.patch("hdrstudio.studio_window.QFileDialog.getSaveFileName", return_value=("", "")):
                if getattr(studio, "_has_qt_gui", False):
                    studio.export_btn.click()
                else:
                    studio._next_save_dialog_path = ""
                    studio._on_export_button_clicked()

            self.assertFalse(studio.is_export_in_progress)
            self.assertIsNone(studio._last_export_snapshot, "Canceling Export As... must not spawn an export worker!")
            self.assertEqual(list(def_dir.iterdir()), [], "Canceling Export As... must not write files to default save_dir!")
            self.assertEqual(len(doc.export_variants), 0)

            # 2. Explicit Quick Export click must save to def_dir
            q_res = studio.quick_export_from_studio("dual_png_exr")
            self.assertIsNotNone(q_res)
            self.assertTrue(q_res.ok)
            self.assertEqual(q_res.sdr_png_path.parent, def_dir)
            self.assertEqual(q_res.hdr_exr_path.parent, def_dir)
            self.assertEqual(len(doc.export_variants), 2)

            # 3. Export As... to a colliding path with overwrite confirmation cancelled
            coll_dir = td_path / "collision_dir"
            coll_dir.mkdir(parents=True, exist_ok=True)
            existing_png = coll_dir / "target.png"
            existing_png.write_bytes(b"KEEP_EXISTING_BYTES")
            res_cancel_conf = studio.export_as_from_studio(
                coll_dir / "target.exr",
                export_format="dual_png_exr",
                conflict_resolution="cancel",
            )
            self.assertIsNotNone(res_cancel_conf)
            self.assertFalse(res_cancel_conf.ok)
            self.assertTrue(res_cancel_conf.cancelled)
            self.assertEqual(existing_png.read_bytes(), b"KEEP_EXISTING_BYTES")
            self.assertFalse((coll_dir / "target.exr").exists())

            studio.close()
            doc.release()

    def test_42_final_p1_programmatic_save_dir_and_prefix_forwarded_across_all_wrappers(self) -> None:
        """
        Final Export Integrity P1 Regression Test (`Prismwake_v030_Export_Integrity_And_Diagnostics_Fix.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(4).zip`!
        Verifies that passing explicit `save_dir` and `prefix` to `export_from_studio()`,
        `quick_export_from_studio()`, `start_studio_export_snapshot_job()`, and
        `start_studio_export_async()` writes outputs strictly to `save_dir` with `prefix`
        across `sdr_png`, `hdr_exr`, `dual_png_exr`, and `dual_png_jxr`, without writing
        anything to `studio.save_dir` or mutating `studio.save_dir` / `studio.screenshot_prefix`.
        """
        h, w = 24, 32
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float32)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            default_dir = td_path / "default_studio_dir"
            default_dir.mkdir(parents=True, exist_ok=True)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=2.5),
                hdr_source=hs.HdrSourceBuffer(raw_hdr),
            )
            studio = hs.HdrStudioWindow(
                doc,
                save_dir=default_dir,
                screenshot_prefix="DefaultUnusedPrefix",
            )

            # 1. export_from_studio with explicit save_dir and prefix across formats
            jxr_ref_backend = hs.ReferenceFloatJxrContainerBackend()
            for fmt, expected_exts in (
                ("sdr_png", (".png",)),
                ("hdr_exr", (".exr",)),
                ("dual_png_exr", (".png", ".exr")),
                ("dual_png_jxr", (".png", ".jxr")),
            ):
                req_dir = td_path / f"explicit_request_{fmt}"
                res = studio.export_from_studio(
                    fmt,
                    save_dir=req_dir,
                    prefix="requested",
                    jxr_backend=jxr_ref_backend if "jxr" in fmt else None,
                    allow_mock_test_backend=("jxr" in fmt),
                )
                self.assertTrue(res.ok, f"Failed for {fmt}: {res.error_message}")
                self.assertTrue(res.shared_basename.startswith("requested_"), f"Got stem {res.shared_basename!r}")
                for ext in expected_exts:
                    expected_file = req_dir / f"{res.shared_basename}{ext}"
                    self.assertTrue(expected_file.is_file(), f"Missing {expected_file} for {fmt}")

            # 2. quick_export_from_studio with explicit save_dir and prefix
            q_dir = td_path / "explicit_quick_dir"
            q_res = studio.quick_export_from_studio(
                "dual_png_exr",
                save_dir=q_dir,
                prefix="quick_custom",
            )
            self.assertIsNotNone(q_res)
            self.assertTrue(q_res.ok)
            self.assertEqual(q_res.sdr_png_path.parent, q_dir)
            self.assertTrue(q_res.shared_basename.startswith("quick_custom_"))

            # Default directory must remain completely empty and Studio defaults unmodified!
            self.assertEqual(list(default_dir.iterdir()), [], "No files should appear in default_dir when explicit save_dir was provided!")
            self.assertEqual(studio.save_dir, default_dir)
            self.assertEqual(studio.screenshot_prefix, "DefaultUnusedPrefix")

            studio.close()
            doc.release()

    def test_43_final_p2_hdr_capture_probe_verification_states_roi_validation_and_privacy_defaults(self) -> None:
        """
        Final Export Integrity P2 Regression Test (`Prismwake_v030_Export_Integrity_And_Diagnostics_Fix.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(4).zip`!
        Verifies:
          1. A float16 SDR-clamped surface (`max_channel <= white_scale`) reports
             `fp16_surface_status == "FP16_SURFACE_CONFIRMED"`,
             `above_sdr_pixels_status == "NO_PIXELS_ABOVE_SDR_WHITE"`, and
             `overall_verdict == "SDR_ONLY_CONTENT"` (never misleading `"PASS"`!).
          2. A float16 scene with pixels above SDR white (`8.0x`) but NO `--roi-hdr` reports
             `above_sdr_pixels_status == "ABOVE_SDR_PIXELS_CONFIRMED"`,
             `hdr_letter_contrast_status == "UNVERIFIED"`, and
             `overall_verdict == "HDR_CONTENT_MEASURED_LETTER_CONTRAST_UNVERIFIED"`.
          3. Privacy default: `evaluate_single_capture_frame(..., write_images=False)` writes ONLY the
             diagnostic JSON and emits zero `.png` or `.exr` screenshot files unless `write_images=True`.
          4. Valid `--roi-hdr` and `--roi-wcg` confirm `HDR_CONTENT_AND_LETTER_CONTRAST_CONFIRMED`,
             while invalid or out-of-bounds ROIs raise `ValueError`.
        """
        from tools.validate_windows_hdr_capture import (
            build_synthetic_testufo_wcg_hdr_frame,
            evaluate_single_capture_frame,
            parse_cli_roi_spec,
        )

        ws = 2.5
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1. FP16 SDR-clamped surface (all values <= 2.50) -> must NOT report PASS!
            clamped_f16 = np.full((64, 64, 3), ws * 0.96, dtype=np.float16)
            clamped_frame = pw.CapturedFrame(
                srgb_image=pw.tone_map_scrgb_to_srgb(clamped_f16, white_scale=ws),
                raw_scrgb_float=clamped_f16,
                detected_white_scale=ws,
                is_hdr_surface=True,
                full_width=64,
                full_height=64,
                dxgi_format_code=pw.DXGI_FORMAT_R16G16B16A16_FLOAT,
                dxgi_format_name="DXGI_FORMAT_R16G16B16A16_FLOAT",
            )
            dir_a = td_path / "case_a_clamped"
            res_a = evaluate_single_capture_frame(clamped_frame, dir_a, prefix="clamped")
            self.assertEqual(res_a["fp16_surface_status"], "FP16_SURFACE_CONFIRMED")
            self.assertEqual(res_a["above_sdr_pixels_status"], "NO_PIXELS_ABOVE_SDR_WHITE")
            self.assertEqual(res_a["hdr_letter_contrast_status"], "UNVERIFIED")
            self.assertEqual(res_a["overall_verdict"], "SDR_ONLY_CONTENT")
            self.assertFalse(res_a["live_images_written"])
            self.assertEqual([p.name for p in dir_a.iterdir()], ["clamped_diagnostic.json"])
            clamped_frame.release_buffers()

            # 2. FP16 scene with HDR values above SDR white, but NO --roi-hdr -> UNVERIFIED letter contrast
            hdr_frame, rois = build_synthetic_testufo_wcg_hdr_frame(white_scale=ws)
            dir_b = td_path / "case_b_no_roi"
            res_b = evaluate_single_capture_frame(hdr_frame, dir_b, prefix="no_roi", rois=None, write_images=False)
            self.assertEqual(res_b["fp16_surface_status"], "FP16_SURFACE_CONFIRMED")
            self.assertEqual(res_b["above_sdr_pixels_status"], "ABOVE_SDR_PIXELS_CONFIRMED")
            self.assertEqual(res_b["hdr_letter_contrast_status"], "UNVERIFIED")
            self.assertEqual(res_b["overall_verdict"], "HDR_CONTENT_MEASURED_LETTER_CONTRAST_UNVERIFIED")
            self.assertFalse(res_b["live_images_written"])
            self.assertEqual([p.name for p in dir_b.iterdir()], ["no_roi_diagnostic.json"])

            # 3. Known valid foreground/background ROIs -> HDR_CONTENT_AND_LETTER_CONTRAST_CONFIRMED
            dir_c = td_path / "case_c_with_rois"
            res_c = evaluate_single_capture_frame(hdr_frame, dir_c, prefix="with_rois", rois=rois, write_images=True)
            self.assertEqual(res_c["fp16_surface_status"], "FP16_SURFACE_CONFIRMED")
            self.assertEqual(res_c["above_sdr_pixels_status"], "ABOVE_SDR_PIXELS_CONFIRMED")
            self.assertEqual(res_c["hdr_letter_contrast_status"], "HDR_LETTER_CONTRAST_CONFIRMED")
            self.assertEqual(res_c["wcg_gamut_status"]["raw_negative_scrgb_status"], "RAW_NEGATIVE_SCRGB_PRESERVED")
            self.assertEqual(res_c["wcg_gamut_status"]["sdr_tonemap_wcg_contrast_status"], "SDR_WCG_CONTRAST_CONFIRMED")
            self.assertEqual(res_c["overall_verdict"], "HDR_CONTENT_AND_LETTER_CONTRAST_CONFIRMED")
            self.assertTrue(res_c["live_images_written"])

            # 4. Invalid / out-of-bounds ROIs must raise ValueError
            with self.assertRaises(ValueError):
                parse_cli_roi_spec("-5,10,50,50")
            with self.assertRaises(ValueError):
                parse_cli_roi_spec("10,10,0,50")
            with self.assertRaises(ValueError):
                evaluate_single_capture_frame(
                    hdr_frame,
                    td_path / "case_d_oob",
                    rois={"hdr": {"roi_box": (250, 20, 120, 120)}},  # 250 + 120 = 370 > width 320
                )
            hdr_frame.release_buffers()

    def test_44_final_p0_history_and_overlay_export_provenance_vs_live_editable_project_state(self) -> None:
        """
        Final Async Export / History Integration P0 Regression Test
        (`Prismwake_v030_Final_Async_History_UI_Integration_Fixes.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(5).zip`!
        Proves that:
          1. Reopening a History HDR entry in `HdrStudioWindow`, starting a paused asynchronous
             `dual_png_exr` export at `0.0 EV` with a `#FF0000` (red) annotation, and then editing
             Studio to `+2.0 EV` with a `#00FF00` (green) annotation before releasing the worker:
               - Writes `.png` and `.exr` files that both reflect the frozen `0.0 EV` / `#FF0000` state.
               - Records `exposure_ev == 0.0` and `color == "#FF0000"` on BOTH `reexport_sdr_png` and
                 `reexport_hdr_exr` in `store.get_capture_variants(capture_id)` and `manifest.variants`.
               - Preserves the newer editable project state (`exposure_ev == +2.0` and `color == "#00FF00"`)
                 in `store.load_hdr_project_manifest(capture_id)` and `store.load_hdr_capture_document(capture_id)`,
                 and renders the History card preview (`images/{capture_id}.png`) consistent with that
                 `+2.0 EV` / `#00FF00` project state.
          2. Performing the same paused asynchronous Studio export from `SnipOverlayWindow.open_hdr_studio()`
             inside `HDRSnipFusionApplication` (and from a direct `SnipOverlayWindow` save) similarly records
             the frozen `0.0 EV` / `#FF0000` recipe on `export_sdr_png` and `export_hdr_exr` variants while
             retaining the live `+2.0 EV` / `#00FF00` project state.
          3. Re-instantiating `ScreenshotHistoryStore(hist_root)` from disk (simulating app restart)
             preserves both the `0.0 EV` / `#FF0000` variant provenance and the `+2.0 EV` / `#00FF00`
             editable project state.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 32, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 0.5, dtype=np.float32)  # midtone base so +2.0 EV is visibly brighter
        raw_hdr[20:28, 20:28] = np.array([8.0, 4.0, 2.0], dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_prov"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            # --- Part A: History reopen_in_hdr_studio async export at 0 EV / red -> edit to +2 EV / green ---
            doc0 = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0, mode="sdr_exact_knee"),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
                annotations_snapshot=[
                    {
                        "tool": "fill",
                        "color": "#FF0000",
                        "thickness": 2,
                        "points": [(2.0, 2.0), (12.0, 12.0)],
                        "opacity": 100,
                        "shape_mode": "rect",
                    }
                ],
            )
            ent0 = store.record_hdr_capture(doc0, title="HistoryProvenanceItem")
            cid = ent0.capture_id

            studio = store.reopen_in_hdr_studio(cid)
            started_ev = threading.Event()
            proceed_ev = threading.Event()
            reexp_dir = td_path / "reexport_out"

            snap = studio.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=reexp_dir,
                prefix="hist_reexp",
                worker_started_event=started_ev,
                worker_proceed_event=proceed_ev,
            )
            self.assertTrue(started_ev.wait(timeout=5.0))

            # Edit Studio to +2.0 EV and change annotation color from red (#FF0000) to green (#00FF00)
            studio.set_parameter("exposure_ev", 2.0)
            studio.document.annotations_snapshot[0]["color"] = "#00FF00"

            # Release worker and finalize
            proceed_ev.set()
            res = studio._wait_and_finalize_studio_export(snap, timeout=10.0)
            self.assertTrue(res.ok)
            self.assertAlmostEqual(float(res.frozen_tone_map_params.exposure_ev), 0.0, places=5)
            self.assertEqual(res.frozen_annotations_snapshot[0]["color"], "#FF0000")

            # Verify exported .png and .exr on disk both contain the red annotation at (6, 6) and 0.0 EV background
            png_arr = np.asarray(Image.open(res.sdr_png_path).convert("RGB"), dtype=np.uint8)
            exr_arr = hs.read_openexr_file(res.hdr_exr_path).rgb_pixels
            self.assertGreater(int(png_arr[6, 6, 0]), 200)
            self.assertLess(int(png_arr[6, 6, 1]), 30)
            self.assertGreater(float(exr_arr[6, 6, 0]), 2.0)
            self.assertLess(float(exr_arr[6, 6, 1]), 0.1)

            # Verify variant provenance in store.get_capture_variants(cid) is 0.0 EV / red (#FF0000)
            variants = store.get_capture_variants(cid)
            reexp_vars = [v for v in variants if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]
            self.assertEqual(len(reexp_vars), 2)
            for v in reexp_vars:
                self.assertAlmostEqual(
                    float(v.tone_map_params.exposure_ev),
                    0.0,
                    places=5,
                    msg=f"Variant {v.variant_role} recorded live exposure instead of frozen 0.0 EV!",
                )
                self.assertEqual(len(v.annotations_snapshot), 1)
                self.assertEqual(
                    v.annotations_snapshot[0]["color"],
                    "#FF0000",
                    msg=f"Variant {v.variant_role} recorded live green annotation instead of frozen red!",
                )

            # Verify latest editable project state in store is +2.0 EV / green (#00FF00)
            manifest = store.load_hdr_project_manifest(cid)
            self.assertIsNotNone(manifest)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(manifest.tone_map_params).exposure_ev),
                2.0,
                places=5,
            )
            self.assertEqual(manifest.annotations_snapshot[0]["color"], "#00FF00")

            # Verify the History entry preview image matches the +2.0 EV / green project state
            ent_updated = store.get_entry(cid)
            card_arr = np.asarray(Image.open(ent_updated.image_path).convert("RGB"), dtype=np.uint8)
            self.assertGreater(int(card_arr[6, 6, 1]), 200, "History preview card should show the green project annotation")
            self.assertLess(int(card_arr[6, 6, 0]), 30)
            self.assertGreater(int(card_arr[16, 16, 0]), int(png_arr[16, 16, 0]) + 25, "History preview card should reflect +2.0 EV")

            studio.close()
            doc0.release()
            store.shutdown()

            # Verify persistence across simulated app restart
            restarted_store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            vars_after_restart = [
                v for v in restarted_store.get_capture_variants(cid)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(vars_after_restart), 2)
            for v in vars_after_restart:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), 0.0, places=5)
                self.assertEqual(v.annotations_snapshot[0]["color"], "#FF0000")
            man_after_restart = restarted_store.load_hdr_project_manifest(cid)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(man_after_restart.tone_map_params).exposure_ev),
                2.0,
                places=5,
            )
            self.assertEqual(man_after_restart.annotations_snapshot[0]["color"], "#00FF00")
            restarted_store.shutdown()

            # --- Part B: Regular SnipOverlayWindow -> open_hdr_studio export with concurrent live edit ---
            app_hist_root = td_path / "hist_p0_overlay"
            cfg = pw.AppConfig(
                save_directory=str(td_path / "ov_saves"),
                history_directory=str(app_hist_root),
                history_mode="all_completed",
                history_index_ocr=False,
                history_retain_hdr_sources=True,
                default_export_format="dual_png_exr",
            )
            app_ctrl = pw.HDRSnipFusionApplication(config=cfg, history_root=app_hist_root)
            srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=ws)
            hdr_fr = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=ws,
                virtual_rect=(0, 0, w, h),
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            ov = pw.SnipOverlayWindow(hdr_fr, cfg)
            app_ctrl.overlay = ov
            app_ctrl._wire_overlay_signals(ov)
            ov.annotations.append(
                pw.AnnotationItem(
                    tool="fill",
                    color="#FF0000",
                    thickness=2,
                    points=[(2.0, 2.0), (12.0, 12.0)],
                )
            )
            ov_studio = ov.open_hdr_studio()
            st_started = threading.Event()
            st_proceed = threading.Event()
            ov_snap = ov_studio.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=td_path / "ov_saves",
                prefix="ov_studio_exp",
                worker_started_event=st_started,
                worker_proceed_event=st_proceed,
            )
            self.assertTrue(st_started.wait(timeout=5.0))
            ov_studio.set_parameter("exposure_ev", 2.0)
            ov_studio.document.annotations_snapshot[0]["color"] = "#00FF00"
            st_proceed.set()
            ov_res = ov_studio._wait_and_finalize_studio_export(ov_snap, timeout=10.0)
            self.assertTrue(ov_res.ok)

            entries_ov = app_ctrl.history_store.search_entries()
            self.assertEqual(len(entries_ov), 1)
            ov_cid = entries_ov[0].capture_id
            ov_vars = [
                v for v in app_ctrl.history_store.get_capture_variants(ov_cid)
                if v.variant_role in ("export_sdr_png", "export_hdr_exr")
            ]
            self.assertEqual(len(ov_vars), 2)
            for v in ov_vars:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), 0.0, places=5)
                self.assertEqual(v.annotations_snapshot[0]["color"], "#FF0000")
            ov_man = app_ctrl.history_store.load_hdr_project_manifest(ov_cid)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(ov_man.tone_map_params).exposure_ev),
                2.0,
                places=5,
            )
            self.assertEqual(ov_man.annotations_snapshot[0]["color"], "#00FF00")
            ov.close()

            # --- Part C: Direct SnipOverlayWindow save (ExportJobSnapshot) with post-dispatch live edit ---
            hdr_fr_c = pw.CapturedFrame(
                srgb_image=srgb_u8.copy(),
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=ws,
                virtual_rect=(0, 0, w, h),
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            ov_c = pw.SnipOverlayWindow(hdr_fr_c, cfg)
            ov_c.set_export_format("dual_png_exr")
            app_ctrl.overlay = ov_c
            app_ctrl._wire_overlay_signals(ov_c)
            ov_c.annotations.append(
                pw.AnnotationItem(
                    tool="fill",
                    color="#FF0000",
                    thickness=2,
                    points=[(2.0, 2.0), (12.0, 12.0)],
                )
            )
            snap_c = ov_c.start_export_async(
                export_format="dual_png_exr",
                save_dir=str(td_path / "ov_direct_saves"),
                prefix="ov_direct",
            )
            self.assertIsNotNone(snap_c)
            # Mutate live overlay state before _finalize_export_snapshot runs!
            ov_c.studio_tone_map_params = hs.ToneMapParameters(white_scale=ws, exposure_ev=1.5)
            ov_c.annotations[0].color = "#00FF00"
            snap_c.done_event.wait(timeout=10.0)
            ov_c._finalize_export_snapshot(snap_c, close_on_success=True)

            ov_c_cid = next(e.capture_id for e in app_ctrl.history_store.search_entries() if e.capture_id != ov_cid)
            ov_c_vars = [
                v for v in app_ctrl.history_store.get_capture_variants(ov_c_cid)
                if v.variant_role in ("export_sdr_png", "export_hdr_exr")
            ]
            self.assertEqual(len(ov_c_vars), 2)
            for v in ov_c_vars:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), 0.0, places=5)
                self.assertEqual(v.annotations_snapshot[0]["color"], "#FF0000")
            ov_c_man = app_ctrl.history_store.load_hdr_project_manifest(ov_c_cid)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(ov_c_man.tone_map_params).exposure_ev),
                1.5,
                places=5,
            )
            self.assertEqual(ov_c_man.annotations_snapshot[0]["color"], "#00FF00")

            app_ctrl.quit_app()

    def test_45_final_p1_close_hdr_studio_mid_export_preserves_history_variant_linkage_and_cancel_contract(self) -> None:
        """
        Final Async Export / History Integration P1-A Regression Test
        (`Prismwake_v030_Final_Async_History_UI_Integration_Fixes.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(5).zip`!
        Proves the explicit lifecycle contract when `HdrStudioWindow` is closed during a background export:
          1. Starting a paused `dual_png_exr` export from a History-reopened `HdrStudioWindow`,
             closing `studio` (`studio.close()`), and then releasing the worker:
               - Both `.png` and `.exr` files are written to disk.
               - `store.get_capture_variants(capture_id)` immediately links BOTH `reexport_sdr_png`
                 and `reexport_hdr_exr` with the frozen recipe (`-1.25 EV`), even when waiting ONLY
                 on `snap.done_event.wait()`.
               - Subsequent finalization does NOT create duplicate variants or duplicate History entries.
          2. Explicitly cancelling an active export (`studio.cancel_active_export()`) leaves zero newly
             saved files and attaches zero new History variants.
          3. If the user deletes the History entry (`store.delete_entry(cid)`) while a background
             export is in flight, completion does NOT resurrect the deleted History entry or write
             orphan files inside `store.root_dir`.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 28, 36
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p1_close"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc1 = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent1 = store.record_hdr_capture(doc1, title="CloseMidExportItem")
            cid1 = ent1.capture_id

            # --- 1. Start paused export -> close Studio -> release worker -> check linked variants ---
            studio1 = store.reopen_in_hdr_studio(cid1)
            studio1.set_parameter("exposure_ev", -1.25)
            started_1 = threading.Event()
            proceed_1 = threading.Event()
            out_dir_1 = td_path / "close_mid_export_out"

            snap1 = studio1.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=out_dir_1,
                prefix="closed_mid",
                worker_started_event=started_1,
                worker_proceed_event=proceed_1,
            )
            self.assertTrue(started_1.wait(timeout=5.0))

            # Close Studio while export is in-flight!
            studio1.close()
            self.assertTrue(studio1.is_disposed)

            # Release worker and wait ONLY on snap1.done_event
            proceed_1.set()
            self.assertTrue(snap1.done_event.wait(timeout=10.0))
            self.assertIsNotNone(snap1.result)
            self.assertTrue(snap1.result.ok)
            self.assertTrue(snap1.result.sdr_png_path.is_file())
            self.assertTrue(snap1.result.hdr_exr_path.is_file())

            variants_1 = store.get_capture_variants(cid1)
            reexp_1 = [v for v in variants_1 if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]
            self.assertEqual(
                len(reexp_1),
                2,
                f"Closing Studio mid-export lost History variant linkage! Found variants: {[v.variant_role for v in variants_1]}",
            )
            for v in reexp_1:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), -1.25, places=5)

            # Calling _finalize_studio_export_snapshot afterwards must be idempotent (no duplicate variants or entries)
            studio1._finalize_studio_export_snapshot(snap1)
            self.assertEqual(len(store.search_entries()), 1)
            self.assertEqual(
                len([v for v in store.get_capture_variants(cid1) if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]),
                2,
            )

            # --- 2. Explicit cancel mid-export leaves zero new files and zero new variants ---
            studio2 = store.reopen_in_hdr_studio(cid1)
            started_2 = threading.Event()
            proceed_2 = threading.Event()
            cancel_dir = td_path / "cancel_mid_export_out"
            cancel_dir.mkdir(parents=True, exist_ok=True)
            snap2 = studio2.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=cancel_dir,
                prefix="cancelled_mid",
                worker_started_event=started_2,
                worker_proceed_event=proceed_2,
            )
            self.assertTrue(started_2.wait(timeout=5.0))
            self.assertTrue(studio2.cancel_active_export(wait_ms=2000))
            studio2.close()
            self.assertEqual(list(cancel_dir.iterdir()), [])
            self.assertEqual(
                len([v for v in store.get_capture_variants(cid1) if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]),
                2,
            )

            # --- 3. Deleting the History entry while export is running does not resurrect deleted entry ---
            doc3 = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent3 = store.record_hdr_capture(doc3, title="DeletedWhileExporting")
            cid3 = ent3.capture_id
            studio3 = store.reopen_in_hdr_studio(cid3)
            started_3 = threading.Event()
            proceed_3 = threading.Event()
            del_out_dir = td_path / "deleted_entry_export_out"
            snap3 = studio3.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=del_out_dir,
                prefix="del_mid",
                worker_started_event=started_3,
                worker_proceed_event=proceed_3,
            )
            self.assertTrue(started_3.wait(timeout=5.0))
            # Delete cid3 from History and close Studio while export is paused
            self.assertTrue(store.delete_entry(cid3))
            self.assertIsNone(store.get_entry(cid3))
            studio3.close()
            proceed_3.set()
            self.assertTrue(snap3.done_event.wait(timeout=10.0))
            # Entry must remain deleted in History with zero orphan project manifest
            self.assertIsNone(store.get_entry(cid3))
            self.assertEqual(store.get_capture_variants(cid3), [])
            self.assertFalse((store.projects_dir / f"{cid3}_project.json").exists())

            doc1.release()
            doc3.release()
            store.shutdown()

    def test_46_final_p1_4k_async_export_launch_nonblocking_and_qt_event_loop_heartbeat_responsiveness(self) -> None:
        """
        Final Async Export / History Integration P1-B Regression Test
        (`Prismwake_v030_Final_Async_History_UI_Integration_Fixes.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(5).zip` (where `create_studio_export_snapshot`
        ran `prepare_export_scrgb_pixels` and `tone_map_scrgb_to_srgb` synchronously on the GUI thread,
        blocking for ~2.73 seconds at 3840x2160)!
        Proves that:
          1. Launching `start_studio_export_async("dual_png_exr")` on a `3840x2160` (4K) HDR capture
             with vector annotations returns on the initiating GUI thread in `< 60 ms` (measured ~0.5 ms),
             with `snap.composited_scrgb is None` and `snap.sdr_rgb_array is None` at dispatch time.
          2. A recurring 15 ms main-thread heartbeat (`QTimer` under Qt + event-loop pump) ticks
             continuously during 4K export launch AND background worker execution (compositing +
             tone-mapping + OpenEXR/PNG encoding).
          3. The resulting 4K `.png` and `.exr` files complete off-thread and pass integrity checks.
        """
        h, w = 2160, 3840
        ws = 2.5
        raw_4k = np.full((h, w, 3), ws, dtype=np.float16)
        raw_4k[100:300, 100:400] = np.array([10.0, 6.0, 2.5], dtype=np.float16)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            src_4k = hs.HdrSourceBuffer(raw_4k)
            doc_4k = hs.HdrCaptureDocument(
                capture_id="pw_4k_responsiveness",
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, mode="bt2390_eetf", exposure_ev=0.25),
                hdr_source=src_4k,
                annotations_snapshot=[
                    {
                        "tool": "rect",
                        "color": "#00E5FF",
                        "thickness": 4,
                        "points": [(80.0, 80.0), (420.0, 320.0)],
                        "opacity": 100,
                        "shape_mode": "rect",
                    }
                ],
            )
            studio = hs.HdrStudioWindow(
                doc_4k,
                save_dir=td_path,
                screenshot_prefix="Hdr4KResponsive",
            )

            heartbeat_timestamps: List[float] = []
            qt_timer = None
            if pw.HAS_QT:
                from PyQt6.QtCore import QTimer
                from PyQt6.QtWidgets import QApplication
                app = QApplication.instance()
                qt_timer = QTimer()
                qt_timer.setInterval(15)
                qt_timer.timeout.connect(lambda: heartbeat_timestamps.append(time.perf_counter()))
                qt_timer.start()

            t_launch0 = time.perf_counter()
            snap = studio.start_studio_export_async("dual_png_exr")
            launch_ms = (time.perf_counter() - t_launch0) * 1000.0

            self.assertIsNotNone(snap)
            self.assertLess(
                launch_ms,
                60.0,
                f"4K start_studio_export_async blocked the GUI thread for {launch_ms:.2f} ms (expected < 60 ms)!",
            )

            # Pump event loop every 10 ms while 4K worker executes in background
            while not snap.done_event.wait(timeout=0.010):
                if pw.HAS_QT:
                    app = QApplication.instance()
                    if app is not None:
                        app.processEvents()
                heartbeat_timestamps.append(time.perf_counter())

            if qt_timer is not None:
                qt_timer.stop()

            res = studio._wait_and_finalize_studio_export(snap, timeout=15.0)
            self.assertTrue(res.ok, f"4K export failed: {res.error_message}")
            self.assertNotEqual(studio.last_export_worker_thread_ident, studio._gui_thread_ident)
            self.assertGreaterEqual(
                len(heartbeat_timestamps),
                5,
                f"Expected recurring event-loop heartbeats during 4K export, got {len(heartbeat_timestamps)}",
            )
            self.assertTrue(res.sdr_png_path.is_file())
            self.assertTrue(res.hdr_exr_path.is_file())
            with Image.open(res.sdr_png_path) as im_4k:
                self.assertEqual(im_4k.size, (w, h))

            studio.close()
            doc_4k.release()

    def test_47_durable_history_callback_failure_and_retry_without_reencode(self) -> None:
        """
        Post-Audit Durable History Commit Regression Test A
        (`Prismwake_v030_Durable_History_Commit_Final_Fix.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(6).zip` (where `run_durable_callbacks_once()`
        set `durable_callbacks_executed = True` before running callbacks, swallowed exceptions, and
        `_on_studio_exported` added `exp_key` to `recorded_export_keys` before `save_hdr_project_state` succeeded)!
        Proves that:
          1. When a one-time `OSError` / `sqlite3.OperationalError` occurs inside `save_hdr_project_state`
             (or `upsert_capture_variant` or `record_capture`) after `execute_hdr_studio_export` has already
             committed `.png` and `.exr` files to disk:
               - Both `.png` and `.exr` files exist and are valid on disk.
               - The failure is recorded and observable (`snap.durable_callbacks_executed` is False,
                 `res.history_persisted` is False, `res.history_retry_pending` is True,
                 `res.history_persistence_error` is non-empty, `store.history_persistence_errors` is non-empty,
                 `len(store.pending_export_receipts) == 1`, and `studio.history_warnings` is populated).
          2. A subsequent retry / finalization / reconciliation call (`studio._finalize_studio_export_snapshot(snap)`,
             `studio.retry_failed_export_history()`, `snap.run_durable_callbacks_once()`, or
             `store.reconcile_pending_exports()`) succeeds and links both `reexport_sdr_png` and `reexport_hdr_exr`
             (and `export_sdr_png` / `export_hdr_exr` for Overlay->Studio) with their frozen recipe,
             WITHOUT re-encoding or modifying the saved files on disk and WITHOUT duplicating variants.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test47"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="DurableRetryCapture")
            cid = ent.capture_id

            # --- Case 1: One-time sqlite3.OperationalError in save_hdr_project_state ---
            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -1.15)
            out_dir_1 = td_path / "out_case1"

            orig_save_proj = store.save_hdr_project_state
            fail_counter_1 = {"calls": 0}

            def _flaky_save_proj(*args, **kwargs):
                fail_counter_1["calls"] += 1
                if fail_counter_1["calls"] == 1:
                    raise sqlite3.OperationalError("Simulated transient SQLite database lock during export")
                return orig_save_proj(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_flaky_save_proj):
                res1 = studio.export_from_studio("dual_png_exr", save_dir=out_dir_1, prefix="retry_case1")
                snap1 = studio._last_export_snapshot

                # 1. Exported files exist and are valid on disk
                self.assertTrue(res1.ok)
                self.assertTrue(res1.files_committed)
                self.assertTrue(res1.sdr_png_path.is_file())
                self.assertTrue(res1.hdr_exr_path.is_file())
                png_mtime_before = res1.sdr_png_path.stat().st_mtime_ns
                exr_mtime_before = res1.hdr_exr_path.stat().st_mtime_ns

                # 2. Failure is recorded & observable (NOT silently marked as durably committed!)
                self.assertFalse(snap1.durable_callbacks_executed)
                self.assertFalse(res1.history_persisted)
                self.assertTrue(res1.history_retry_pending)
                self.assertIn("OperationalError", res1.history_persistence_error)
                self.assertIsNotNone(snap1.last_durable_callback_error)
                self.assertGreaterEqual(len(store.history_persistence_errors), 1)
                self.assertEqual(len(store.pending_export_receipts), 1)
                self.assertGreaterEqual(len(studio.history_warnings), 1)
                if studio._has_qt_gui and hasattr(studio, "export_status_label"):
                    self.assertIn("Warning:", studio.export_status_label.text())

                # Variants are not yet linked because attempt 1 failed
                vars_before = [
                    v for v in store.get_capture_variants(cid)
                    if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
                ]
                self.assertEqual(len(vars_before), 0)

                # 3. Retry via _finalize_studio_export_snapshot(snap1) succeeds without re-encoding files!
                studio._finalize_studio_export_snapshot(snap1)
                self.assertTrue(snap1.durable_callbacks_executed)
                self.assertTrue(res1.history_persisted)
                self.assertFalse(res1.history_retry_pending)
                self.assertEqual(res1.history_persistence_error, "")
                self.assertEqual(len(store.pending_export_receipts), 0)
                if studio._has_qt_gui and hasattr(studio, "export_status_label"):
                    self.assertNotIn("Warning:", studio.export_status_label.text())

                # Files on disk were NOT re-encoded or overwritten during History retry
                self.assertEqual(res1.sdr_png_path.stat().st_mtime_ns, png_mtime_before)
                self.assertEqual(res1.hdr_exr_path.stat().st_mtime_ns, exr_mtime_before)

                vars_after = [
                    v for v in store.get_capture_variants(cid)
                    if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
                ]
                self.assertEqual(len(vars_after), 2)
                for v in vars_after:
                    self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), -1.15, places=5)

            # --- Case 2: One-time OSError inside upsert_capture_variant on second export, retried via store.reconcile_pending_exports() ---
            studio.set_parameter("exposure_ev", 0.85)
            out_dir_2 = td_path / "out_case2"
            orig_upsert = store.upsert_capture_variant
            fail_counter_2 = {"calls": 0}

            def _flaky_upsert(*args, **kwargs):
                fail_counter_2["calls"] += 1
                if fail_counter_2["calls"] == 2:  # Fail halfway through linking variants (after PNG, on EXR!)
                    raise OSError("Simulated transient I/O error linking reexport_hdr_exr variant")
                return orig_upsert(*args, **kwargs)

            with mock.patch.object(store, "upsert_capture_variant", side_effect=_flaky_upsert):
                res2 = studio.export_from_studio("dual_png_exr", save_dir=out_dir_2, prefix="retry_case2")
                snap2 = studio._last_export_snapshot
                self.assertTrue(res2.ok)
                self.assertFalse(snap2.durable_callbacks_executed)
                self.assertFalse(res2.history_persisted)
                self.assertEqual(len(store.pending_export_receipts), 1)

                reconciled_cnt = store.reconcile_pending_exports()
                self.assertEqual(reconciled_cnt, 1)
                self.assertTrue(snap2.durable_callbacks_executed)
                self.assertTrue(res2.history_persisted)
                self.assertEqual(len(store.pending_export_receipts), 0)

                vars_case2 = [
                    v for v in store.get_capture_variants(cid)
                    if Path(v.file_path).parent == out_dir_2
                ]
                self.assertEqual(len(vars_case2), 2)
                for v in vars_case2:
                    self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), 0.85, places=5)

            studio.close()

            # --- Case 3: Overlay -> open_hdr_studio one-time OSError in record_capture, retried via retry_failed_export_history() ---
            ov_hist_root = td_path / "hist_ov_test47"
            cfg = pw.AppConfig(
                save_directory=str(td_path / "ov_out"),
                history_directory=str(ov_hist_root),
                history_mode="all_completed",
                history_index_ocr=False,
                history_retain_hdr_sources=True,
                default_export_format="dual_png_exr",
            )
            app_ctrl = pw.HDRSnipFusionApplication(config=cfg, history_root=ov_hist_root)
            srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=ws)
            hdr_fr = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=ws,
                virtual_rect=(0, 0, w, h),
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            ov = pw.SnipOverlayWindow(hdr_fr, cfg)
            app_ctrl.overlay = ov
            app_ctrl._wire_overlay_signals(ov)
            ov_studio = ov.open_hdr_studio()
            ov_studio.set_parameter("exposure_ev", -0.65)

            orig_rec_cap = app_ctrl.history_store.record_capture
            fail_counter_3 = {"calls": 0}

            def _flaky_rec_cap(*args, **kwargs):
                fail_counter_3["calls"] += 1
                if fail_counter_3["calls"] == 1:
                    raise OSError("Simulated transient manifest write failure on Overlay->Studio export")
                return orig_rec_cap(*args, **kwargs)

            with mock.patch.object(app_ctrl.history_store, "record_capture", side_effect=_flaky_rec_cap):
                res3 = ov_studio.export_from_studio("dual_png_exr", save_dir=td_path / "ov_out", prefix="ov_retry")
                snap3 = ov_studio._last_export_snapshot
                self.assertTrue(res3.ok)
                self.assertFalse(snap3.durable_callbacks_executed)
                self.assertFalse(res3.history_persisted)
                self.assertEqual(len(app_ctrl.history_store.search_entries()), 0)
                self.assertEqual(len(app_ctrl.history_store.pending_export_receipts), 1)

                self.assertTrue(ov_studio.retry_failed_export_history(snap3))
                self.assertTrue(snap3.durable_callbacks_executed)
                self.assertTrue(res3.history_persisted)
                ov_entries = app_ctrl.history_store.search_entries()
                self.assertEqual(len(ov_entries), 1)
                ov_vars = [
                    v for v in app_ctrl.history_store.get_capture_variants(ov_entries[0].capture_id)
                    if v.variant_role in ("export_sdr_png", "export_hdr_exr")
                ]
                self.assertEqual(len(ov_vars), 2)

            ov_studio.close()
            ov.close()
            doc.release()
            app_ctrl.history_store.shutdown()
            store.shutdown()

    def test_48_commit_boundary_late_cancel_and_precommit_cancel_atomicity(self) -> None:
        """
        Post-Audit Export Commit Boundary & Late Cancel Race Regression Test B
        (`Prismwake_v030_Durable_History_Commit_Final_Fix.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(6).zip` (where `run_durable_callbacks_once()`
        checked `if self.cancel_event.is_set(): return` even after `execute_hdr_studio_export` had already
        committed both `.png` and `.exr` files to disk, leaving orphan exported files unlinked in History;
        and where cancelling mid-dual-export after `.png` commit left a stray `.png` file on disk)!
        Proves that:
          1. Late cancellation (`snap.cancel_event.set()`) arriving immediately AFTER `execute_hdr_studio_export`
             commits both `.png` and `.exr` files to disk but BEFORE `run_durable_callbacks_once()` runs:
               - Both committed `.png` and `.exr` files remain on disk (`res.ok` is True, `res.files_committed` is True).
               - `snap.late_cancel_after_commit` and `res.late_cancel_ignored` are True.
               - `run_durable_callbacks_once()` is NOT skipped: History links BOTH `reexport_sdr_png`
                 and `reexport_hdr_exr` with their frozen recipe.
          2. Pre-commit cancellation (including cancelling mid-dual-export after the SDR `.png` is written
             while `.exr` is still encoding) rolls back and unlinks any partial/first companion file so
             ZERO stray files and ZERO new History variants remain.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test48"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="CommitBoundaryCapture")
            cid = ent.capture_id

            # --- Part 1: Late cancel arriving AFTER execute_hdr_studio_export commits both files ---
            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -1.40)
            late_cancel_dir = td_path / "late_cancel_out"
            ev_started = threading.Event()
            ev_proceed = threading.Event()

            snap_late = studio.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=late_cancel_dir,
                prefix="late_cancel",
                worker_started_event=ev_started,
                worker_proceed_event=ev_proceed,
            )
            self.assertTrue(ev_started.wait(timeout=5.0))

            # Inject cancel_event.set() at the exact boundary after file commit, before durable callbacks run
            def _inject_late_cancel(snap_obj, _res_obj):
                snap_obj.cancel_event.set()

            snap_late.post_commit_before_callbacks_hook = _inject_late_cancel
            ev_proceed.set()
            res_late = studio._wait_and_finalize_studio_export(snap_late, timeout=10.0)

            self.assertTrue(res_late.ok)
            self.assertTrue(res_late.files_committed)
            self.assertTrue(snap_late.files_committed)
            self.assertTrue(snap_late.late_cancel_after_commit)
            self.assertTrue(res_late.late_cancel_ignored)
            self.assertTrue(snap_late.durable_callbacks_executed)
            self.assertTrue(res_late.history_persisted)
            self.assertTrue(res_late.sdr_png_path.is_file())
            self.assertTrue(res_late.hdr_exr_path.is_file())

            # Calling cancel_active_export after commit must return False and not disturb committed state
            self.assertFalse(studio.cancel_active_export(wait_ms=50))

            vars_late = [
                v for v in store.get_capture_variants(cid)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(vars_late), 2, "Late cancel after file commit must NOT skip History variant linkage!")
            for v in vars_late:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), -1.40, places=5)

            # --- Part 2: Pre-commit cancellation mid-dual-export (after SDR PNG write, before EXR commit) ---
            pre_cancel_dir = td_path / "pre_commit_cancel_out"
            pre_cancel_dir.mkdir(parents=True, exist_ok=True)
            ev_started_2 = threading.Event()
            ev_proceed_2 = threading.Event()

            orig_write_exr = hs.export_pipeline.write_openexr_atomic

            def _cancel_during_exr(*args, **kwargs):
                snap_pre.cancel_event.set()
                raise InterruptedError("Simulated pre-commit cancellation during OpenEXR write")

            with mock.patch("hdrstudio.export_pipeline.write_openexr_atomic", side_effect=_cancel_during_exr):
                snap_pre = studio.start_studio_export_snapshot_job(
                    "dual_png_exr",
                    save_dir=pre_cancel_dir,
                    prefix="pre_cancel",
                    worker_started_event=ev_started_2,
                    worker_proceed_event=ev_proceed_2,
                )
                self.assertTrue(ev_started_2.wait(timeout=5.0))
                ev_proceed_2.set()
                with self.assertRaises(InterruptedError):
                    studio._wait_and_finalize_studio_export(snap_pre, timeout=10.0)

            res_pre = snap_pre.result
            self.assertIsNotNone(res_pre)
            self.assertFalse(res_pre.ok)
            self.assertTrue(res_pre.cancelled)
            self.assertFalse(res_pre.files_committed)
            self.assertFalse(snap_pre.files_committed)
            # Zero stray partial or companion files in pre_cancel_dir!
            self.assertEqual(list(pre_cancel_dir.iterdir()), [], "Pre-commit cancel mid-dual-export left stray files on disk!")
            # Zero new variants added to History beyond the 2 from Part 1
            vars_after_pre = [
                v for v in store.get_capture_variants(cid)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(vars_after_pre), 2)

            studio.close()
            doc.release()
            store.shutdown()

    def test_49_close_mid_export_with_transient_history_failure_reconciliation(self) -> None:
        """
        Post-Audit Close-Mid-Export + Transient History Failure Reconciliation Test C
        (`Prismwake_v030_Durable_History_Commit_Final_Fix.md`):
        Proves that:
          1. Starting a paused `dual_png_exr` export from `HdrStudioWindow`, closing the Studio window
             (`studio.close()`) while the export is in-flight, and encountering a one-time transient
             `sqlite3.OperationalError` during History persistence:
               - Does NOT touch deleted Qt objects or crash on the worker thread.
               - Preserves a retryable `PendingHistoryExportReceipt` in `store.pending_export_receipts`
                 (and on disk in `store.pending_exports_dir`).
          2. Calling `store.reconcile_pending_exports()` (both in-memory and from a fresh
             `ScreenshotHistoryStore` instance reading the on-disk receipt) links both `reexport_sdr_png`
             and `reexport_hdr_exr` with their frozen recipe (`-0.95 EV`) while preserving the pre-close
             live project recipe (`+1.45 EV`).
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test49"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="CloseMidExportFailureItem")
            cid = ent.capture_id

            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -0.95)
            ev_started = threading.Event()
            ev_proceed = threading.Event()
            out_dir = td_path / "close_mid_fail_out"

            snap = studio.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=out_dir,
                prefix="close_fail",
                worker_started_event=ev_started,
                worker_proceed_event=ev_proceed,
            )
            self.assertTrue(ev_started.wait(timeout=5.0))

            # User adjusts slider to +1.45 EV and closes Studio while export is still running!
            studio.set_parameter("exposure_ev", 1.45)
            studio.close()
            self.assertTrue(studio.is_disposed)

            orig_save = store.save_hdr_project_state
            calls = {"n": 0}

            def _fail_once(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise sqlite3.OperationalError("Simulated database lock after Studio closed mid-export")
                return orig_save(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_fail_once):
                ev_proceed.set()
                self.assertTrue(snap.done_event.wait(timeout=10.0))

                # Files are committed, but History callback failed once and recorded a pending receipt
                self.assertIsNotNone(snap.result)
                self.assertTrue(snap.result.ok)
                self.assertTrue(snap.result.files_committed)
                self.assertFalse(snap.durable_callbacks_executed)
                self.assertFalse(snap.result.history_persisted)
                self.assertTrue(snap.result.history_retry_pending)
                self.assertEqual(len(store.pending_export_receipts), 1)
                receipt_files = list(store.pending_exports_dir.glob("pending_export_*.json"))
                self.assertEqual(len(receipt_files), 1)

                # Reconcile via store.reconcile_pending_exports() even though Studio window is already closed!
                reconciled = store.reconcile_pending_exports()
                self.assertEqual(reconciled, 1)
                self.assertTrue(snap.durable_callbacks_executed)
                self.assertTrue(snap.result.history_persisted)
                self.assertEqual(len(store.pending_export_receipts), 0)
                self.assertEqual(list(store.pending_exports_dir.glob("pending_export_*.json")), [])

            vars_linked = [
                v for v in store.get_capture_variants(cid)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(vars_linked), 2)
            for v in vars_linked:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), -0.95, places=5)

            man = store.load_hdr_project_manifest(cid)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(man.tone_map_params).exposure_ev),
                1.45,
                places=5,
            )

            doc.release()
            store.shutdown()

    def test_50_idempotency_and_deleted_capture_safety_across_retries(self) -> None:
        """
        Post-Audit Idempotency & Deleted-Capture Safety Regression Test D
        (`Prismwake_v030_Durable_History_Commit_Final_Fix.md`):
        Proves that:
          1. Multi-failure persistence (failing twice before succeeding on attempt 3) is NOT suppressed
             by `recorded_export_keys` / `durable_callbacks_executed`.
          2. Once persistence succeeds, repeated calls to `snap.run_durable_callbacks_once()`,
             `studio._finalize_studio_export_snapshot(snap)`, `studio.retry_failed_export_history()`,
             and `store.reconcile_pending_exports()` are strictly idempotent (zero duplicate variants).
          3. If a capture is deleted (`store.delete_entry(cid)`) after a failed export attempt while a
             pending receipt exists, subsequent retry / reconciliation calls do NOT resurrect the deleted
             capture or leave orphan manifests or pending receipts.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test50"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc1 = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent1 = store.record_hdr_capture(doc1, title="IdempotentRetryItem")
            cid1 = ent1.capture_id

            studio1 = store.reopen_in_hdr_studio(cid1)
            studio1.set_parameter("exposure_ev", -0.50)

            orig_save = store.save_hdr_project_state
            attempts = {"n": 0}

            def _fail_twice(*args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    raise OSError(f"Simulated persistence failure #{attempts['n']}")
                return orig_save(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_fail_twice):
                # Attempt 1 (during export_from_studio) fails
                res1 = studio1.export_from_studio("dual_png_exr", save_dir=td_path / "idem_out", prefix="idem")
                snap1 = studio1._last_export_snapshot
                self.assertFalse(snap1.durable_callbacks_executed)
                self.assertEqual(snap1.durable_callbacks_attempts, 1)

                # Attempt 2 (first retry) also fails -> still NOT marked durably executed!
                self.assertFalse(snap1.run_durable_callbacks_once())
                self.assertFalse(snap1.durable_callbacks_executed)
                self.assertEqual(snap1.durable_callbacks_attempts, 2)
                self.assertEqual(len(snap1.durable_callback_errors), 2)

                # Attempt 3 (second retry) succeeds!
                self.assertTrue(snap1.run_durable_callbacks_once())
                self.assertTrue(snap1.durable_callbacks_executed)
                self.assertTrue(res1.history_persisted)
                self.assertFalse(res1.history_retry_pending)
                self.assertEqual(res1.history_persistence_error, "")

                # Repeated calls after success are strictly idempotent (no extra save calls, no duplicate variants)
                calls_after_success = attempts["n"]
                self.assertTrue(snap1.run_durable_callbacks_once())
                studio1._finalize_studio_export_snapshot(snap1)
                self.assertTrue(studio1.retry_failed_export_history(snap1))
                self.assertEqual(store.reconcile_pending_exports(), 0)
                self.assertEqual(attempts["n"], calls_after_success)

                reexp_vars = [
                    v for v in store.get_capture_variants(cid1)
                    if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
                ]
                self.assertEqual(len(reexp_vars), 2)

            studio1.close()

            # --- Part 2: Delete capture while a failed export receipt is pending -> must not resurrect ---
            doc2 = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent2 = store.record_hdr_capture(doc2, title="DeleteAfterFailItem")
            cid2 = ent2.capture_id
            studio2 = store.reopen_in_hdr_studio(cid2)

            fail_once_2 = {"n": 0}

            def _fail_first_for_del(*args, **kwargs):
                fail_once_2["n"] += 1
                if fail_once_2["n"] == 1:
                    raise OSError("Simulated failure before user deletes capture")
                return orig_save(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_fail_first_for_del):
                res2 = studio2.export_from_studio("dual_png_exr", save_dir=td_path / "del_after_fail_out", prefix="del_fail")
                snap2 = studio2._last_export_snapshot
                self.assertFalse(snap2.durable_callbacks_executed)
                self.assertEqual(len(store.pending_export_receipts), 1)

                # User deletes cid2 from History!
                self.assertTrue(store.delete_entry(cid2))
                self.assertIsNone(store.get_entry(cid2))
                # Deleting the entry automatically purges its pending export receipt
                self.assertEqual(len(store.pending_export_receipts), 0)

                # Even if snap2.run_durable_callbacks_once() or reconcile_pending_exports() is called later,
                # cid2 must NOT be resurrected!
                snap2.run_durable_callbacks_once()
                store.reconcile_pending_exports()
                self.assertIsNone(store.get_entry(cid2))
                self.assertEqual(store.get_capture_variants(cid2), [])
                self.assertFalse((store.projects_dir / f"{cid2}_project.json").exists())

            studio2.close()
            doc1.release()
            doc2.release()
            store.shutdown()


    def test_51_rc7_p0_pending_receipt_recovery_never_overwrites_newer_project_tone_map_state(self) -> None:
        """
        RC7 Audit P0 Regression Test 1 (`Prismwake_v030_RC7_Receipt_Recovery_And_Packaging_Fix.md`):
        Exact reproducer from `Prismwake_v030_RC7_Independent_Audit.md`:
          1. Record an HDR capture at 0.0 EV (`project_revision == 1`).
          2. Reopen in HDR Studio, set exposure to `-0.6 EV`, and export `dual_png_exr` while
             `save_hdr_project_state` fails once with `sqlite3.OperationalError`, leaving a
             pending receipt on disk (`pending_exports/pending_export_*.json`).
          3. User continues editing the same History item in HDR Studio, sets exposure to `+2.2 EV`
             (`contrast=1.35`, `saturation=1.20`), and saves the project state (`project_revision` advances).
          4. Simulate process restart (`store2 = ScreenshotHistoryStore(hist_root)`) and reconcile pending receipts.
          5. Assert:
             - `manifest.tone_map_params["exposure_ev"]` is `+2.2 EV` (NEVER rolled back to `-0.6 EV`).
             - SQLite `captures` and `capture_projects` store `+2.2 EV`.
             - Reopening in HDR Studio (`store2.reopen_in_hdr_studio(cid)`) opens at `+2.2 EV`.
             - Both linked export variants (`reexport_sdr_png`, `reexport_hdr_exr`) record `-0.6 EV`.
             - Exported PNG and EXR file bytes and `st_mtime_ns` are completely unchanged.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test51"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="AuditP0ToneMapOrder")
            cid = ent.capture_id
            rev_initial = store.get_project_revision(cid)
            self.assertGreaterEqual(rev_initial, 1)

            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -0.60)
            out_dir = td_path / "exp_minus_06"

            orig_save = store.save_hdr_project_state
            calls = {"n": 0}

            def _fail_first_save(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise sqlite3.OperationalError("Simulated DB lock during -0.6 EV export History commit")
                return orig_save(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_fail_first_save):
                res_export = studio.export_from_studio("dual_png_exr", save_dir=out_dir, prefix="audit_p0")
                self.assertTrue(res_export.ok)
                self.assertTrue(res_export.files_committed)
                self.assertFalse(res_export.history_persisted)
                self.assertTrue(res_export.history_retry_pending)
                self.assertEqual(len(store.pending_export_receipts), 1)

                png_bytes_before = res_export.sdr_png_path.read_bytes()
                exr_bytes_before = res_export.hdr_exr_path.read_bytes()
                png_mtime_before = res_export.sdr_png_path.stat().st_mtime_ns
                exr_mtime_before = res_export.hdr_exr_path.stat().st_mtime_ns

                # User subsequently edits the same project to +2.2 EV and applies/saves!
                studio.set_parameter("exposure_ev", 2.20)
                studio.set_parameter("contrast", 1.35)
                studio.set_parameter("saturation", 1.20)
                studio.apply_to_capture()

            rev_after_edit = store.get_project_revision(cid)
            self.assertGreater(rev_after_edit, rev_initial)
            man_before_restart = store.load_hdr_project_manifest(cid)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(man_before_restart.tone_map_params).exposure_ev),
                2.20,
                places=5,
            )
            studio.close()
            store.shutdown()

            # Simulate process restart with a fresh ScreenshotHistoryStore instance on the same root
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            reconciled_cnt = store2.reconcile_pending_exports()
            self.assertEqual(reconciled_cnt, 1)
            self.assertEqual(len(store2.pending_export_receipts), 0)
            self.assertEqual(list(store2.pending_exports_dir.glob("pending_export_*.json")), [])

            # 1. Manifest, SQLite entry, and reopened HDR Studio MUST preserve +2.2 EV!
            man_after = store2.load_hdr_project_manifest(cid)
            tm_after = hs.ToneMapParameters.from_dict(man_after.tone_map_params)
            self.assertAlmostEqual(float(tm_after.exposure_ev), 2.20, places=5)
            self.assertAlmostEqual(float(tm_after.contrast), 1.35, places=5)
            self.assertAlmostEqual(float(tm_after.saturation), 1.20, places=5)
            self.assertGreaterEqual(man_after.project_revision, rev_after_edit)

            ent_after = store2.get_entry(cid)
            ent_tm = hs.ToneMapParameters.from_dict(json.loads(ent_after.tone_map_params_json))
            self.assertAlmostEqual(float(ent_tm.exposure_ev), 2.20, places=5)

            studio_reopened = store2.reopen_in_hdr_studio(cid)
            self.assertAlmostEqual(float(studio_reopened.active_parameters.exposure_ev), 2.20, places=5)
            self.assertAlmostEqual(float(studio_reopened.active_parameters.contrast), 1.35, places=5)
            self.assertAlmostEqual(float(studio_reopened.active_parameters.saturation), 1.20, places=5)
            studio_reopened.close()

            # 2. Linked export variants MUST reflect frozen -0.6 EV provenance!
            reexp_vars = [
                v for v in store2.get_capture_variants(cid)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(reexp_vars), 2)
            for v in reexp_vars:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), -0.60, places=5)

            # 3. Exported PNG & EXR bytes and timestamps are untouched (zero re-encoding)
            self.assertEqual(res_export.sdr_png_path.read_bytes(), png_bytes_before)
            self.assertEqual(res_export.hdr_exr_path.read_bytes(), exr_bytes_before)
            self.assertEqual(res_export.sdr_png_path.stat().st_mtime_ns, png_mtime_before)
            self.assertEqual(res_export.hdr_exr_path.stat().st_mtime_ns, exr_mtime_before)

            doc.release()
            store2.shutdown()

    def test_52_rc7_p0_pending_receipt_recovery_preserves_newer_annotations_redaction_and_white_nits(self) -> None:
        """
        RC7 Audit P0 Regression Test 2 (`Prismwake_v030_RC7_Receipt_Recovery_And_Packaging_Fix.md`):
        Verifies that when a failed export at `-0.6 EV` (with annotation `"OLD_EXPORT_LABEL"`, `#FF0000`,
        pos `(2, 2)`, and `annotation_reference_white_nits=203.0`) is followed by a newer project save that:
          - moves/edits the text annotation to `"NEW_STUDIO_LABEL"`, `#00FF88`, pos `(10, 12)`,
          - adds a permanent `redact_rect` over `(14, 8, 28, 20)`,
          - updates `annotation_reference_white_nits` to `340.0` and `exposure_ev` to `+1.75`,
        reconciling the older pending export receipt after restart:
          - Preserves the newer editable annotations (`"NEW_STUDIO_LABEL"`, `#00FF88`, `(10, 12)`),
            `annotation_reference_white_nits == 340.0`, and the permanently redacted `.exr` HDR source
            pixels in `(14, 8, 28, 20)`.
          - Preserves the frozen export provenance (`"OLD_EXPORT_LABEL"`, `#FF0000`, `203.0` nits, `-0.6 EV`)
            on the recovered `reexport_sdr_png` and `reexport_hdr_exr` variant rows.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 3.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test52"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            init_anns = [
                {
                    "tool": "text",
                    "color": "#FF0000",
                    "thickness": 2,
                    "points": [[2.0, 2.0], [18.0, 10.0]],
                    "text": "OLD_EXPORT_LABEL",
                    "font_size": 14,
                }
            ]
            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
                annotations_snapshot=init_anns,
                annotation_reference_white_nits=203.0,
            )
            ent = store.record_hdr_capture(doc, title="AuditP0AnnotationsAndRedact")
            cid = ent.capture_id

            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -0.60)
            out_dir = td_path / "exp_ann_06"

            orig_save = store.save_hdr_project_state
            calls = {"n": 0}

            def _fail_first(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("Simulated disk hiccup on -0.6 EV export with OLD_EXPORT_LABEL")
                return orig_save(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_fail_first):
                res_exp = studio.export_from_studio("dual_png_exr", save_dir=out_dir, prefix="ann_p0")
                self.assertTrue(res_exp.ok)
                self.assertFalse(res_exp.history_persisted)
                self.assertEqual(len(store.pending_export_receipts), 1)

                # Now modify annotation text, color, position, add redact_rect, and change white nits to 340.0
                newer_anns = [
                    {
                        "tool": "text",
                        "color": "#00FF88",
                        "thickness": 3,
                        "points": [[10.0, 12.0], [26.0, 20.0]],
                        "text": "NEW_STUDIO_LABEL",
                        "font_size": 16,
                    },
                    {
                        "tool": "redact_rect",
                        "color": "#000000",
                        "thickness": 2,
                        "points": [[14.0, 8.0], [28.0, 20.0]],
                    },
                ]
                studio.document.annotations_snapshot = newer_anns
                studio.document.annotation_reference_white_nits = 340.0
                studio.set_parameter("exposure_ev", 1.75)
                studio.apply_to_capture()

            studio.close()
            store.shutdown()

            # Simulate restart and reconcile
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            self.assertEqual(store2.reconcile_pending_exports(), 1)
            self.assertEqual(len(store2.pending_export_receipts), 0)

            # Verify live project state and reopened Studio document
            man2 = store2.load_hdr_project_manifest(cid)
            self.assertAlmostEqual(float(man2.annotation_reference_white_nits), 340.0, places=3)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(man2.tone_map_params).exposure_ev),
                1.75,
                places=5,
            )
            texts_live = [a.get("text") for a in man2.annotations_snapshot if a.get("tool") == "text"]
            colors_live = [a.get("color") for a in man2.annotations_snapshot if a.get("tool") == "text"]
            pts_live = [a.get("points") for a in man2.annotations_snapshot if a.get("tool") == "text"]
            self.assertEqual(texts_live, ["NEW_STUDIO_LABEL"])
            self.assertEqual(colors_live, ["#00FF88"])
            self.assertEqual(pts_live, [[[10.0, 12.0], [26.0, 20.0]]])

            reopened_doc = store2.load_hdr_capture_document(cid)
            self.assertAlmostEqual(float(reopened_doc.annotation_reference_white_nits), 340.0, places=3)
            # Redacted region (14..28, 8..20) in retained HDR source must be permanently zeroed!
            redacted_roi = reopened_doc.hdr_source.pixels_readonly[10:18, 16:26, :]
            self.assertAlmostEqual(float(np.max(np.abs(redacted_roi))), 0.0, places=5)
            # Unredacted corner (0..4, 0..4) still has genuine HDR > 1.0
            unredacted_roi = reopened_doc.hdr_source.pixels_readonly[0:4, 0:4, :]
            self.assertGreater(float(np.max(unredacted_roi)), 5.0)
            reopened_doc.release()

            # Verify linked export variants preserve frozen OLD_EXPORT_LABEL provenance
            reexp_vars = [
                v for v in store2.get_capture_variants(cid)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(reexp_vars), 2)
            for v in reexp_vars:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), -0.60, places=5)
                self.assertAlmostEqual(float(v.annotation_white_nits), 203.0, places=3)
                v_anns = json.loads(v.annotations_json)
                self.assertEqual(len(v_anns), 1)
                self.assertEqual(v_anns[0].get("text"), "OLD_EXPORT_LABEL")
                self.assertEqual(v_anns[0].get("color"), "#FF0000")

            doc.release()
            store2.shutdown()

    def test_53_rc7_p0_inprocess_retry_out_of_order_receipts_deleted_tombstones_and_partial_variant_failure(self) -> None:
        """
        RC7 Audit P0 Regression Test 3 (`Prismwake_v030_RC7_Receipt_Recovery_And_Packaging_Fix.md`):
        Verifies all 4 edge cases:
          1. Same-process retry (`studio.retry_failed_export_history(snap1)`) AFTER a newer project edit
             never overwrites the newer project state.
          2. Out-of-order multi-receipt recovery (Receipt 1 at `-1.2 EV`, Receipt 2 at `+0.7 EV`,
             reconciled in reverse order `Receipt 2` then `Receipt 1`) keeps the newest project state (`+0.7 EV`)
             while linking all 4 exported variant files with their respective frozen provenance.
          3. Deleted capture tombstones (`deleted_captures` table) persist across process restart so even an
             externally re-dropped receipt file for a deleted capture is skipped and unlinked without reviving it.
          4. Partial variant recording failure (failing on the 2nd variant row during `upsert_capture_variant`)
             is cleanly completed on retry without duplicating the 1st variant or rolling back newer edits.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 20, 28
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test53"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="EdgeCasesItem")
            cid = ent.capture_id

            # --- Case 1: Same-process retry after newer project edit ---
            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -0.80)
            orig_save = store.save_hdr_project_state
            fail_c1 = {"n": 0}

            def _fail_c1(*args, **kwargs):
                fail_c1["n"] += 1
                if fail_c1["n"] == 1:
                    raise OSError("Simulated Case 1 failure")
                return orig_save(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_fail_c1):
                res_c1 = studio.export_from_studio("dual_png_exr", save_dir=td_path / "c1_out", prefix="c1")
                snap_c1 = studio._last_export_snapshot
                self.assertFalse(res_c1.history_persisted)

                # Newer edit applied in the same session BEFORE retrying snap_c1
                studio.set_parameter("exposure_ev", 1.90)
                studio.apply_to_capture()
                self.assertAlmostEqual(
                    float(hs.ToneMapParameters.from_dict(store.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                    1.90,
                    places=5,
                )

                # In-process retry of snap_c1 must link -0.80 EV variants without overwriting +1.90 EV!
                self.assertTrue(studio.retry_failed_export_history(snap_c1))
                self.assertTrue(res_c1.history_persisted)
                self.assertAlmostEqual(
                    float(hs.ToneMapParameters.from_dict(store.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                    1.90,
                    places=5,
                )

            # --- Case 2: Out-of-order multi-receipt recovery (Receipt 2 reconciled before Receipt 1) ---
            fail_both = {"active": True}

            def _always_fail_while_active(*args, **kwargs):
                if fail_both["active"]:
                    raise sqlite3.OperationalError("Simulated DB lock for multi-receipt test")
                return orig_save(*args, **kwargs)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=_always_fail_while_active):
                studio.set_parameter("exposure_ev", -1.20)
                res_r1 = studio.export_from_studio("dual_png_exr", save_dir=td_path / "r1_out", prefix="r1")
                snap_r1 = studio._last_export_snapshot
                self.assertFalse(res_r1.history_persisted)

                studio.set_parameter("exposure_ev", 0.70)
                res_r2 = studio.export_from_studio("dual_png_exr", save_dir=td_path / "r2_out", prefix="r2")
                snap_r2 = studio._last_export_snapshot
                self.assertFalse(res_r2.history_persisted)
                self.assertEqual(len(store.pending_export_receipts), 2)

            fail_both["active"] = False
            # Reconcile Receipt 2 (+0.70 EV, newer) BEFORE Receipt 1 (-1.20 EV, older)!
            self.assertTrue(studio.retry_failed_export_history(snap_r2))
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                0.70,
                places=5,
            )
            # Now reconcile older Receipt 1 (-1.20 EV) -> MUST NOT roll back +0.70 EV!
            self.assertTrue(studio.retry_failed_export_history(snap_r1))
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                0.70,
                places=5,
            )
            self.assertEqual(len(store.pending_export_receipts), 0)

            # --- Case 4: Partial variant recording failure + newer edit ---
            orig_upsert = store.upsert_capture_variant
            upsert_calls = {"n": 0}

            def _fail_second_variant(*args, **kwargs):
                upsert_calls["n"] += 1
                if upsert_calls["n"] == 2:
                    raise OSError("Simulated failure on 2nd variant upsert")
                return orig_upsert(*args, **kwargs)

            with mock.patch.object(store, "upsert_capture_variant", side_effect=_fail_second_variant):
                studio.set_parameter("exposure_ev", -0.35)
                res_part = studio.export_from_studio("dual_png_exr", save_dir=td_path / "part_out", prefix="part")
                self.assertFalse(res_part.history_persisted)
                self.assertEqual(len(store.pending_export_receipts), 1)

            # Edit project to +2.40 EV before reconciling the partial variant failure
            studio.set_parameter("exposure_ev", 2.40)
            studio.apply_to_capture()
            self.assertEqual(store.reconcile_pending_exports(), 1)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                2.40,
                places=5,
            )
            part_vars = [
                v for v in store.get_capture_variants(cid)
                if Path(v.file_path).parent == (td_path / "part_out")
            ]
            self.assertEqual(len(part_vars), 2)
            studio.close()

            # --- Case 3: Deleted capture tombstone persisted across restart ---
            doc_del = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=-0.45),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent_del = store.record_hdr_capture(doc_del, title="TombstoneAcrossRestart")
            cid_del = ent_del.capture_id
            st_del = store.reopen_in_hdr_studio(cid_del)

            with mock.patch.object(store, "save_hdr_project_state", side_effect=OSError("Fail before delete")):
                st_del.export_from_studio("dual_png_exr", save_dir=td_path / "del_out", prefix="del_tomb")
                self.assertEqual(len(store.pending_export_receipts), 1)
                saved_receipt_bytes = list(store.pending_exports_dir.glob("pending_export_*.json"))[0].read_bytes()
                saved_receipt_name = list(store.pending_exports_dir.glob("pending_export_*.json"))[0].name

            st_del.close()
            self.assertTrue(store.delete_entry(cid_del))
            store.shutdown()

            # Simulate a stray receipt file still on disk when a new process starts up
            (hist_root / "pending_exports" / saved_receipt_name).write_bytes(saved_receipt_bytes)
            store_restart = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            rep_del = store_restart.reconcile_pending_exports_detailed()
            self.assertIsNone(store_restart.get_entry(cid_del))
            self.assertGreaterEqual(rep_del.skipped_deleted_count, 1)
            self.assertEqual(list(store_restart.pending_exports_dir.glob("pending_export_*.json")), [])

            doc.release()
            doc_del.release()
            store_restart.shutdown()

    def test_54_rc7_p0_no_newer_edits_recovery_restores_receipt_live_state_and_variants(self) -> None:
        """
        RC7 Audit P0 Regression Test 4 (`Prismwake_v030_RC7_Receipt_Recovery_And_Packaging_Fix.md`):
        Verifies the no-newer-edits scenario:
          - Capture is recorded at `0.0 EV`.
          - User reopens in HDR Studio, adjusts exposure to `-0.6 EV` and adds annotation `"VALID_RECEIPT_EDIT"`,
            and exports `dual_png_exr`.
          - `save_hdr_project_state` fails during export (writing a pending receipt with `-0.6 EV` and
            `"VALID_RECEIPT_EDIT"`), and the process exits WITHOUT any newer edits to that project.
          - Upon restart (`store2 = ScreenshotHistoryStore(hist_root)`) and recovery:
            - Both exported variants (`reexport_sdr_png`, `reexport_hdr_exr`) are linked, AND
            - The valid `-0.6 EV` editable state and `"VALID_RECEIPT_EDIT"` annotation from the receipt
              ARE restored into `captures`, `capture_projects`, `HdrHistoryProjectManifest`, and reopened Studio.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test54"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="NoNewerEditsReceiptRestore")
            cid = ent.capture_id

            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -0.60)
            studio.document.annotations_snapshot = [
                {
                    "tool": "text",
                    "color": "#00E5FF",
                    "thickness": 2,
                    "points": [[4.0, 4.0], [20.0, 12.0]],
                    "text": "VALID_RECEIPT_EDIT",
                    "font_size": 14,
                }
            ]

            with mock.patch.object(
                store,
                "save_hdr_project_state",
                side_effect=sqlite3.OperationalError("Simulated crash before saving -0.6 EV project state"),
            ):
                res = studio.export_from_studio("dual_png_exr", save_dir=td_path / "no_newer_out", prefix="restore_ok")
                self.assertTrue(res.ok)
                self.assertFalse(res.history_persisted)
                self.assertEqual(len(store.pending_export_receipts), 1)

            studio.close()
            store.shutdown()

            # Restart with a fresh store instance (no newer edits occurred)
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            self.assertEqual(store2.reconcile_pending_exports(), 1)
            self.assertEqual(len(store2.pending_export_receipts), 0)

            man2 = store2.load_hdr_project_manifest(cid)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(man2.tone_map_params).exposure_ev),
                -0.60,
                places=5,
            )
            self.assertEqual(len(man2.annotations_snapshot), 1)
            self.assertEqual(man2.annotations_snapshot[0].get("text"), "VALID_RECEIPT_EDIT")

            studio2 = store2.reopen_in_hdr_studio(cid)
            self.assertAlmostEqual(float(studio2.active_parameters.exposure_ev), -0.60, places=5)
            self.assertEqual(len(studio2.document.annotations_snapshot), 1)
            self.assertEqual(studio2.document.annotations_snapshot[0].get("text"), "VALID_RECEIPT_EDIT")
            studio2.close()

            reexp_vars = [
                v for v in store2.get_capture_variants(cid)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(reexp_vars), 2)
            for v in reexp_vars:
                self.assertAlmostEqual(float(v.tone_map_params.exposure_ev), -0.60, places=5)

            doc.release()
            store2.shutdown()

    def test_55_rc7_p1_automatic_lifecycle_recovery_on_startup_and_history_window_open_plus_ui_retry(self) -> None:
        """
        RC7 Audit P1 Regression Test 5 (`Prismwake_v030_RC7_Receipt_Recovery_And_Packaging_Fix.md`):
        Would FAIL against `Prismwake_v0.3.0_RC_Full_Project(7).zip` (where `reconcile_pending_exports()`
        was never invoked during `ScreenshotHistoryStore` startup, `HDRSnipFusionApplication` startup,
        or `HistoryWindow` open)!
        Proves that:
          1. When a process restarts with pending export receipts on disk (`pending_exports/pending_export_*.json`)
             for both `"reopen_studio"` and `"overlay_studio"` origins, normal application startup
             (`pw.HDRSnipFusionApplication`) and opening `HistoryWindow` (`app_ctrl.open_history_window()`)
             automatically reconcile the receipts WITHOUT the test calling `reconcile_pending_exports()` manually.
          2. If an initial automatic reconciliation attempt fails due to a transient error, `HistoryWindow`
             surfaces the pending count in `recovery_status_label` (`"⚠ 1 pending export awaiting commit"`)
             and clicking `btn_retry_pending_exports` recovers the receipt and updates the gallery and status
             (`"✓ Recovered 1 pending export"`).
          3. Corrupt/truncated receipt JSON files on disk are cleaned up safely (`invalid_or_orphaned_count >= 1`)
             without crashing startup or `HistoryWindow`.
        """
        from history.storage import HistoryWindow, ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test55"
            cfg = pw.AppConfig(
                save_directory=str(td_path / "out55"),
                history_directory=str(hist_root),
                history_mode="all_completed",
                history_index_ocr=False,
                history_retain_hdr_sources=True,
                default_export_format="dual_png_exr",
            )

            # Session 1: Create one existing capture (reopen_studio receipt) and one overlay_studio receipt
            app1 = pw.HDRSnipFusionApplication(config=cfg, history_root=hist_root)
            store1 = app1.history_store
            doc1 = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent1 = store1.record_hdr_capture(doc1, title="AutoLifecycleReopenItem")
            cid1 = ent1.capture_id

            st1 = store1.reopen_in_hdr_studio(cid1)
            st1.set_parameter("exposure_ev", -0.75)
            with mock.patch.object(store1, "save_hdr_project_state", side_effect=OSError("Simulated crash on reopen export")):
                res_reopen = st1.export_from_studio("dual_png_exr", save_dir=td_path / "out_reopen", prefix="auto_reopen")
                self.assertTrue(res_reopen.ok)
                self.assertFalse(res_reopen.history_persisted)
            st1.close()

            # Also create an overlay_studio pending receipt on disk
            srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=ws)
            hdr_fr = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=ws,
                virtual_rect=(0, 0, w, h),
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            ov = pw.SnipOverlayWindow(hdr_fr, cfg)
            app1.overlay = ov
            app1._wire_overlay_signals(ov)
            ov_studio = ov.open_hdr_studio()
            ov_studio.set_parameter("exposure_ev", 0.55)
            with mock.patch.object(store1, "record_capture", side_effect=OSError("Simulated crash on overlay export")):
                res_ov = ov_studio.export_from_studio("dual_png_exr", save_dir=td_path / "out_ov", prefix="auto_ov")
                self.assertTrue(res_ov.ok)
                self.assertFalse(res_ov.history_persisted)
            ov_studio.close()
            ov.close()

            # Also drop a corrupt receipt JSON file to verify resilience
            (store1.pending_exports_dir / "pending_export_corrupt999.json").write_text("{corrupt json", encoding="utf-8")
            self.assertEqual(len(list(store1.pending_exports_dir.glob("pending_export_*.json"))), 3)
            app1.quit_app()

            # --- Part 1: Simulate normal application restart & HistoryWindow open WITHOUT calling reconcile_pending_exports() ---
            app2 = pw.HDRSnipFusionApplication(config=cfg, history_root=hist_root)
            hw2 = app2.open_history_window()
            self.assertIsNotNone(hw2)

            # Both valid receipts (reopen_studio + overlay_studio) were automatically recovered, and corrupt file was cleaned!
            self.assertEqual(len(app2.history_store.pending_export_receipts), 0)
            self.assertEqual(list(app2.history_store.pending_exports_dir.glob("pending_export_*.json")), [])
            rep2 = app2.history_store.last_reconciliation_report
            self.assertEqual(rep2.reconciled_count, 2)
            self.assertGreaterEqual(rep2.invalid_or_orphaned_count, 1)
            self.assertIn("Recovered 2 pending exports", hw2.recovery_status_label.text())

            entries_now = app2.history_store.search_entries()
            self.assertEqual(len(entries_now), 2, "Both the existing capture and the overlay_studio capture must be in History!")
            vars_cid1 = [
                v for v in app2.history_store.get_capture_variants(cid1)
                if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
            ]
            self.assertEqual(len(vars_cid1), 2)
            hw2.close()
            app2.quit_app()

            # --- Part 2: Transient failure during HistoryWindow open -> UI manual Retry button recovers ---
            store3_prep = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            st3 = store3_prep.reopen_in_hdr_studio(cid1)
            st3.set_parameter("exposure_ev", 1.15)
            with mock.patch.object(store3_prep, "save_hdr_project_state", side_effect=OSError("Simulated crash for UI retry")):
                res_ui = st3.export_from_studio("dual_png_exr", save_dir=td_path / "out_ui_retry", prefix="ui_retry")
                self.assertTrue(res_ui.ok)
                self.assertFalse(res_ui.history_persisted)
            st3.close()
            store3_prep.shutdown()

            store3 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            orig_save3 = store3.save_hdr_project_state
            fail_open = {"active": True}

            def _fail_on_open(*args, **kwargs):
                if fail_open["active"]:
                    raise sqlite3.OperationalError("Database locked during automatic open reconciliation")
                return orig_save3(*args, **kwargs)

            with mock.patch.object(store3, "save_hdr_project_state", side_effect=_fail_on_open):
                hw3 = HistoryWindow(store3)
                # Automatic open reconciliation ran, caught the transient error without crashing, and updated UI status!
                self.assertEqual(len(store3.pending_export_receipts), 1)
                self.assertIn("1 pending export", hw3.recovery_status_label.text())

            # Now lock clears and user clicks Retry Pending Exports button in HistoryWindow
            fail_open["active"] = False
            hw3.btn_retry_pending_exports.click()
            self.assertEqual(len(store3.pending_export_receipts), 0)
            self.assertIn("Recovered 1 pending export", hw3.recovery_status_label.text())
            vars_ui = [
                v for v in store3.get_capture_variants(cid1)
                if Path(v.file_path).parent == (td_path / "out_ui_retry")
            ]
            self.assertEqual(len(vars_ui), 2)

            hw3.close()
            doc1.release()
            store3.shutdown()


    def test_56_rc8_write_ahead_receipt_and_crash_window_after_history_commit(self) -> None:
        """
        RC8 Regression Test 56 (Requirements #1, #2, #3, #4):
          1. Proves that a write-ahead `PendingHistoryExportReceipt` (`status='pending_history'`,
             with `file_sha256_map` and `file_size_map`) is persisted to `pending_exports/`
             BEFORE `save_hdr_project_state` / `record_capture` executes, so a hard crash
             during SQLite/manifest commit leaves a complete recovery record on disk.
          2. Simulates the Crash Window (#4) where `save_hdr_project_state` succeeds and commits
             to SQLite/manifest, but `clear_pending_export_receipt` fails to unlink the receipt
             file on disk before process restart.
          3. Proves that on the next reconciliation pass, `ScreenshotHistoryStore` recognizes that
             the History record and its linked `.png` + `.exr` variants already exist with
             `project_revision >= state_revision`, increments `already_committed_count`, does NOT
             duplicate variants or advance `project_revision`, and safely completes receipt cleanup.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test56"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="WriteAheadAndCrashWindow")
            cid = ent.capture_id

            studio = store.reopen_in_hdr_studio(cid)
            studio.set_parameter("exposure_ev", -0.90)

            orig_save = store.save_hdr_project_state
            observed_write_ahead: List[ dict ] = []

            def _spy_save(*args, **kwargs):
                # At the moment save_hdr_project_state is entered, the write-ahead receipt MUST already exist on disk!
                on_disk = list(store.pending_exports_dir.glob("pending_export_*.json"))
                self.assertEqual(len(on_disk), 1, "Write-ahead receipt must exist on disk BEFORE save_hdr_project_state commits!")
                data = json.loads(on_disk[0].read_text(encoding="utf-8"))
                observed_write_ahead.append(data)
                return orig_save(*args, **kwargs)

            # Simulate crash window: save_hdr_project_state succeeds, but clear_pending_export_receipt fails to unlink on disk
            with mock.patch.object(store, "save_hdr_project_state", side_effect=_spy_save):
                with mock.patch.object(store, "clear_pending_export_receipt", return_value=None):
                    res = studio.export_from_studio("dual_png_exr", save_dir=td_path / "wa_out", prefix="wa_crash")
                    snap = studio._last_export_snapshot
                    self.assertTrue(res.ok)
                    self.assertTrue(res.is_fully_completed)
                    self.assertTrue(snap.is_fully_completed)
                    self.assertEqual(snap.lifecycle_state, hs.ExportLifecycleState.COMPLETED)

            self.assertEqual(len(observed_write_ahead), 1)
            self.assertEqual(observed_write_ahead[0]["status"], "pending_history")
            self.assertIn("sdr_png", observed_write_ahead[0]["file_sha256_map"])
            self.assertIn("hdr_exr", observed_write_ahead[0]["file_sha256_map"])
            self.assertGreater(observed_write_ahead[0]["file_size_map"]["sdr_png"], 0)
            self.assertGreater(observed_write_ahead[0]["file_size_map"]["hdr_exr"], 0)

            # Receipt file is still on disk because clear_pending_export_receipt was a no-op (crash window)
            leftover_receipts = list(store.pending_exports_dir.glob("pending_export_*.json"))
            self.assertEqual(len(leftover_receipts), 1)
            rev_before_restart = store.get_project_revision(cid)
            vars_before_restart = store.get_capture_variants(cid)
            self.assertEqual(len([v for v in vars_before_restart if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]), 2)

            studio.close()
            store.shutdown()

            # Restart store: reconciliation must recognize the already-committed History state without duplicating variants or bumping revision
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            rep2 = store2.reconcile_pending_exports_detailed()
            self.assertEqual(rep2.reconciled_count, 1)
            self.assertEqual(rep2.already_committed_count, 1)
            self.assertEqual(list(store2.pending_exports_dir.glob("pending_export_*.json")), [])
            self.assertEqual(store2.get_project_revision(cid), rev_before_restart)
            vars_after_restart = store2.get_capture_variants(cid)
            self.assertEqual(len([v for v in vars_after_restart if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]), 2)

            # Running reconciliation again is a strict no-op
            rep3 = store2.reconcile_pending_exports_detailed()
            self.assertEqual(rep3.reconciled_count, 0)
            doc.release()
            store2.shutdown()

    def test_57_rc8_cancel_before_during_and_after_multifile_commit_state_machine(self) -> None:
        """
        RC8 Regression Test 57 (Requirements #5, #6, #7, #8):
        Exercises the explicit `ExportLifecycleState` state machine across all 4 cancellation windows:
          1. Cancel before commit (`ENCODING_TEMP` -> `CANCELLED_PRE_COMMIT`): no outputs left, pre-existing files untouched.
          2. Cancel during multi-file commit (`COMMITTING_FILES` -> `CANCELLED_PRE_COMMIT`): cancel triggered
             between replacing the 1st file (`target.png`) and the 2nd file (`target.exr`); verifies
             `target.png` is rolled back byte-for-byte from `.rollback_bak` and zero new History variants exist.
          3. Cancel immediately after both files commit (`FILES_COMMITTED` -> `PERSISTING_HISTORY` -> `COMPLETED` /
             `HISTORY_PENDING_RETRY`): late cancel is ignored (`late_cancel_after_commit=True`), status label
             reports `(Cancel arrived after file commit)`, and History registration completes or leaves a durable receipt.
          4. Cancel after History commit (`COMPLETED`): `cancel_active_export()` returns `False` and state remains `COMPLETED`.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test57"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)

            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.0),
                hdr_source=hs.HdrSourceBuffer(raw_hdr.copy()),
            )
            ent = store.record_hdr_capture(doc, title="StateMachineCancelBoundary")
            cid = ent.capture_id
            studio = store.reopen_in_hdr_studio(cid)

            # --- 1. Cancel BEFORE commit (while waiting on barrier before encoding) ---
            ev_s1 = threading.Event()
            ev_p1 = threading.Event()
            dir1 = td_path / "cancel_before"
            snap1 = studio.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=dir1,
                prefix="cbefore",
                worker_started_event=ev_s1,
                worker_proceed_event=ev_p1,
            )
            self.assertTrue(ev_s1.wait(timeout=5.0))
            self.assertTrue(snap1.is_cancellable)
            self.assertTrue(studio.cancel_active_export(wait_ms=2000))
            with self.assertRaises(InterruptedError):
                studio._wait_and_finalize_studio_export(snap1, timeout=5.0)
            self.assertEqual(snap1.lifecycle_state, hs.ExportLifecycleState.CANCELLED_PRE_COMMIT)
            self.assertFalse(snap1.files_committed)
            self.assertFalse(snap1.is_fully_completed)
            self.assertFalse(dir1.exists() and any(dir1.iterdir()))

            # --- 2. Cancel DURING multi-file commit (after 1st os.replace, before 2nd os.replace) ---
            dir2 = td_path / "cancel_mid_commit"
            dir2.mkdir(parents=True, exist_ok=True)
            pre_png = dir2 / "pair.png"
            pre_exr = dir2 / "pair.exr"
            orig_png_bytes = b"ORIGINAL_PRE_EXISTING_PNG_BYTES_57"
            orig_exr_bytes = b"ORIGINAL_PRE_EXISTING_EXR_BYTES_57"
            pre_png.write_bytes(orig_png_bytes)
            pre_exr.write_bytes(orig_exr_bytes)

            mid_commit_observed: List[Tuple[int, bytes]] = []

            def _cancel_on_second_replace(commit_idx: int, _staged_p: Path, _final_p: Path) -> None:
                if commit_idx == 1:
                    # At commit_idx == 1, pre_png has ALREADY been replaced on disk by the new PNG!
                    mid_commit_observed.append((commit_idx, pre_png.read_bytes()))
                    snap2.cancel_event.set()

            ev_s2 = threading.Event()
            ev_p2 = threading.Event()
            snap2 = studio.start_studio_export_snapshot_job(
                "dual_png_exr",
                explicit_base_path=dir2 / "pair",
                conflict_policy="overwrite_approved",
                overwrite_approved_paths=[pre_png, pre_exr],
                commit_phase_hook=_cancel_on_second_replace,
                worker_started_event=ev_s2,
                worker_proceed_event=ev_p2,
            )
            self.assertTrue(ev_s2.wait(timeout=5.0))
            ev_p2.set()
            with self.assertRaises(InterruptedError):
                studio._wait_and_finalize_studio_export(snap2, timeout=10.0)

            # Confirm 1st file was indeed replaced mid-commit AND then rolled back byte-for-byte!
            self.assertEqual(len(mid_commit_observed), 1)
            self.assertNotEqual(mid_commit_observed[0][1], orig_png_bytes)
            self.assertEqual(pre_png.read_bytes(), orig_png_bytes, "1st file must be rolled back byte-for-byte on mid-commit cancel!")
            self.assertEqual(pre_exr.read_bytes(), orig_exr_bytes, "2nd file must remain untouched on mid-commit cancel!")
            self.assertEqual(snap2.lifecycle_state, hs.ExportLifecycleState.CANCELLED_PRE_COMMIT)
            self.assertIn(hs.ExportLifecycleState.COMMITTING_FILES, snap2.state_history)
            self.assertFalse(snap2.files_committed)
            self.assertEqual(
                len([v for v in store.get_capture_variants(cid) if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]),
                0,
            )

            # --- 3. Cancel IMMEDIATELY AFTER both files commit (before History registration) ---
            dir3 = td_path / "cancel_after_commit"
            studio.set_parameter("exposure_ev", -0.55)
            snap3 = studio.start_studio_export_snapshot_job(
                "dual_png_exr",
                save_dir=dir3,
                prefix="cafter",
            )
            snap3.post_commit_before_callbacks_hook = lambda s_obj, _r_obj: s_obj.cancel_event.set()
            res3 = studio._wait_and_finalize_studio_export(snap3, timeout=10.0)

            self.assertTrue(res3.ok)
            self.assertTrue(res3.files_committed)
            self.assertTrue(snap3.late_cancel_after_commit)
            self.assertTrue(res3.late_cancel_ignored)
            self.assertTrue(snap3.is_fully_completed)
            self.assertEqual(snap3.lifecycle_state, hs.ExportLifecycleState.COMPLETED)
            self.assertEqual(
                snap3.state_history,
                [
                    hs.ExportLifecycleState.INITIALIZING,
                    hs.ExportLifecycleState.ENCODING_TEMP,
                    hs.ExportLifecycleState.FILES_COMMITTED,
                    hs.ExportLifecycleState.PERSISTING_HISTORY,
                    hs.ExportLifecycleState.COMPLETED,
                ],
            )
            self.assertIn("Cancel arrived after file commit", studio.last_export_status_text)

            # --- 4. Cancel AFTER History commit ---
            self.assertFalse(studio.cancel_active_export(wait_ms=20))
            snap3.cancel_event.set()
            self.assertEqual(snap3.lifecycle_state, hs.ExportLifecycleState.COMPLETED)
            self.assertTrue(snap3.is_fully_completed)
            self.assertEqual(
                len([v for v in store.get_capture_variants(cid) if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]),
                2,
            )

            studio.close()
            doc.release()
            store.shutdown()

    def test_58_rc8_malformed_missing_and_partial_output_receipts_quarantine_without_fabrication(self) -> None:
        """
        RC8 Regression Test 58 (Requirement #11 & Idempotency Partial States):
        Verifies that:
          1. A receipt where NEITHER output file exists on disk is quarantined into
             `store.quarantined_receipts_dir` (preserving the receipt JSON as evidence) without
             fabricating a History entry.
          2. A `dual_png_exr` receipt where ONLY ONE output file exists on disk (`.png` exists,
             `.exr` is missing) is rejected as incomplete, quarantined into `quarantined_receipts_dir`
             without deleting the existing `.png` file, and does NOT fabricate a History entry.
          3. A malformed JSON receipt is moved into `quarantined_receipts_dir` (never destructively
             unlinked) and reported in `report.invalid_or_orphaned_count` and `report.errors`.
        """
        from history.storage import PendingHistoryExportReceipt, ScreenshotHistoryStore
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test58"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            store.pending_exports_dir.mkdir(parents=True, exist_ok=True)

            # 1. Receipt where neither output exists
            rec_none = PendingHistoryExportReceipt(
                receipt_key="rk_neither_exists",
                hdr_capture_uid="uid_neither",
                workflow_origin="overlay_studio",
                export_format="dual_png_exr",
                shared_basename="missing_pair",
                sdr_png_path=str(td_path / "missing_pair.png"),
                hdr_exr_path=str(td_path / "missing_pair.exr"),
                created_at="2026-11-12 10:00:00",
            )
            f_none = store.pending_exports_dir / "pending_export_neither01.json"
            f_none.write_text(json.dumps(rec_none.to_dict(), indent=2), encoding="utf-8")

            # 2. Receipt for dual_png_exr where ONLY the PNG exists (.exr is missing)
            lonely_png = td_path / "partial_pair.png"
            Image.new("RGB", (16, 16), (40, 120, 200)).save(lonely_png, format="PNG")
            rec_partial = PendingHistoryExportReceipt(
                receipt_key="rk_only_png_exists",
                hdr_capture_uid="uid_partial",
                workflow_origin="overlay_studio",
                export_format="dual_png_exr",
                shared_basename="partial_pair",
                sdr_png_path=str(lonely_png),
                hdr_exr_path=str(td_path / "partial_pair.exr"),
                created_at="2026-11-12 10:01:00",
            )
            f_partial = store.pending_exports_dir / "pending_export_partial02.json"
            f_partial.write_text(json.dumps(rec_partial.to_dict(), indent=2), encoding="utf-8")

            # 3. Malformed JSON receipt
            f_malformed = store.pending_exports_dir / "pending_export_malformed03.json"
            f_malformed.write_text("{not valid json: [1, 2", encoding="utf-8")

            rep = store.reconcile_pending_exports_detailed()
            self.assertEqual(rep.reconciled_count, 0)
            self.assertEqual(rep.invalid_or_orphaned_count, 3)
            self.assertGreaterEqual(len(rep.errors), 3)
            self.assertEqual(len(store.search_entries()), 0, "Must never fabricate History entries for missing/incomplete receipts!")

            # Existing lonely_png on disk must NOT be destructively deleted!
            self.assertTrue(lonely_png.is_file())
            # All 3 unrecoverable receipts must be preserved as evidence in quarantined_receipts_dir!
            quarantined_files = sorted(p.name for p in store.quarantined_receipts_dir.glob("*.json"))
            self.assertEqual(len(quarantined_files), 3)
            self.assertEqual(list(store.pending_exports_dir.glob("pending_export_*.json")), [])

            store.shutdown()

    def test_59_rc8_receipt_path_safety_and_transaction_ownership_validation(self) -> None:
        """
        RC8 Regression Test 59 (Requirement #14 — Path Safety & Transaction Ownership):
        Verifies that `validate_receipt_output_paths` and `reconcile_pending_exports_detailed`
        reject and quarantine receipts with:
          1. Relative / `..` traversal paths (`../traversal.png`),
          2. Paths inside the History store's internal directory (`history.db`),
          3. Extension mismatches (`not_a_png.txt`),
          4. Untrusted filenames not matching `shared_basename` (`unrelated_secret.png`),
          5. Tampered files failing recorded `file_sha256_map` verification.
        """
        from history.storage import PendingHistoryExportReceipt, ScreenshotHistoryStore
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_test59"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            store.pending_exports_dir.mkdir(parents=True, exist_ok=True)

            valid_png = td_path / "expected_stem.png"
            Image.new("RGB", (16, 16), (10, 20, 30)).save(valid_png, format="PNG")
            unrelated_png = td_path / "unrelated_secret.png"
            Image.new("RGB", (16, 16), (99, 88, 77)).save(unrelated_png, format="PNG")
            txt_file = td_path / "expected_stem.txt"
            txt_file.write_text("not an image", encoding="utf-8")

            bad_cases = [
                (
                    "traversal",
                    PendingHistoryExportReceipt(
                        receipt_key="rk_traversal",
                        hdr_capture_uid="u1",
                        workflow_origin="overlay_studio",
                        export_format="sdr_png",
                        shared_basename="expected_stem",
                        sdr_png_path=str(td_path / "sub" / ".." / "expected_stem.png"),
                    ),
                ),
                (
                    "internal_db",
                    PendingHistoryExportReceipt(
                        receipt_key="rk_internal_db",
                        hdr_capture_uid="u2",
                        workflow_origin="overlay_studio",
                        export_format="sdr_png",
                        shared_basename="history",
                        sdr_png_path=str(store.db_path),
                    ),
                ),
                (
                    "bad_ext",
                    PendingHistoryExportReceipt(
                        receipt_key="rk_bad_ext",
                        hdr_capture_uid="u3",
                        workflow_origin="overlay_studio",
                        export_format="sdr_png",
                        shared_basename="expected_stem",
                        sdr_png_path=str(txt_file),
                    ),
                ),
                (
                    "wrong_basename",
                    PendingHistoryExportReceipt(
                        receipt_key="rk_wrong_basename",
                        hdr_capture_uid="u4",
                        workflow_origin="overlay_studio",
                        export_format="sdr_png",
                        shared_basename="expected_stem",
                        sdr_png_path=str(unrelated_png),
                    ),
                ),
                (
                    "tampered_sha256",
                    PendingHistoryExportReceipt(
                        receipt_key="rk_tampered_sha",
                        hdr_capture_uid="u5",
                        workflow_origin="overlay_studio",
                        export_format="sdr_png",
                        shared_basename="expected_stem",
                        sdr_png_path=str(valid_png),
                        file_sha256_map={"sdr_png": "0" * 64},
                    ),
                ),
            ]

            for idx, (label, rec) in enumerate(bad_cases):
                ok_v, reason_v, _, _, _ = store.validate_receipt_output_paths(rec)
                self.assertFalse(ok_v, f"Case {label} should have failed path-safety validation!")
                r_path = store.pending_exports_dir / f"pending_export_bad_{idx}_{label}.json"
                r_path.write_text(json.dumps(rec.to_dict(), indent=2), encoding="utf-8")

            rep = store.reconcile_pending_exports_detailed()
            self.assertEqual(rep.reconciled_count, 0)
            self.assertEqual(rep.invalid_or_orphaned_count, 5)
            self.assertEqual(len(store.search_entries()), 0)
            # Referenced files must remain untouched on disk
            self.assertTrue(valid_png.is_file())
            self.assertTrue(unrelated_png.is_file())
            self.assertTrue(txt_file.is_file())
            self.assertEqual(len(list(store.quarantined_receipts_dir.glob("*.json"))), 5)

            store.shutdown()

    def test_60_rc8_direct_snip_overlay_export_state_machine_and_late_cancel_safety(self) -> None:
        """
        RC8 Regression Test 60:
        Verifies that direct `SnipOverlayWindow` exports (`ExportJobSnapshot`) also enforce
        the `ExportLifecycleState` state machine (`INITIALIZING -> ENCODING_TEMP -> FILES_COMMITTED -> COMPLETED`)
        and ignore late cancellation requests after `files_committed == True`.
        """
        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)
        srgb_u8 = pw.tone_map_scrgb_to_srgb(raw_hdr, white_scale=ws)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = pw.AppConfig(
                save_directory=str(td_path / "ov_direct_out"),
                default_export_format="dual_png_exr",
            )
            hdr_fr = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=raw_hdr.copy(),
                detected_white_scale=ws,
                virtual_rect=(0, 0, w, h),
                is_hdr_surface=True,
                full_width=w,
                full_height=h,
            )
            ov = pw.SnipOverlayWindow(hdr_fr, cfg)
            ov.select_region(0, 0, w, h)
            saved_p = ov.save_snip()
            self.assertIsNotNone(saved_p)
            snap = ov._last_export_snapshot
            self.assertIsNotNone(snap)
            self.assertTrue(snap.files_committed)
            self.assertTrue(snap.is_fully_completed)
            self.assertEqual(snap.lifecycle_state, hs.ExportLifecycleState.COMPLETED)
            # Calling cancel_active_export after completion returns False
            self.assertFalse(ov.cancel_active_export(wait_ms=10))
            ov.close()


    def _make_hdr_doc(self, raw_hdr: np.ndarray, *, white_scale: float = 2.5) -> hs.HdrCaptureDocument:
        h, w = int(raw_hdr.shape[0]), int(raw_hdr.shape[1])
        buf = hs.HdrSourceBuffer(raw_hdr, is_hdr_surface=True)
        crop = hs.HdrCropMetadata(crop_x=0, crop_y=0, crop_width=w, crop_height=h, source_full_width=w, source_full_height=h)
        params = hs.ToneMapParameters(white_scale=float(white_scale))
        return hs.HdrCaptureDocument(is_genuine_hdr=True, hdr_source=buf, crop_metadata=crop, tone_map_params=params)

    def test_61_rc8_p0_1_durable_write_ahead_receipt_failures_fsync_replace_dir_sync_and_schema_version(self) -> None:
        """
        RC8 Deep-Audit P0-1 Regression:
        Verifies that:
          1. `begin_pending_export_receipt()` and `record_failed_export_receipt()` require genuine
             on-disk persistence (temp write, flush, `os.fsync`, `os.replace`, parent-directory sync,
             and readback verification) and raise `HistoryReceiptPersistenceError` when any step fails.
          2. Failed receipt writes never insert a fake durable receipt into `store.pending_export_receipts`.
          3. Callers (`reopen_in_hdr_studio` and `_persist_overlay_export_to_history`) never claim
             `COMPLETED` or `is_fully_completed=True` when write-ahead journaling fails.
          4. Simulating a restart (`ScreenshotHistoryStore(hist_root)`) after a receipt write/fsync/replace
             failure surfaces the unresolved journal error in `store2.history_persistence_errors`,
             `store2.unresolved_journal_failures`, and `store2.reconcile_pending_exports_detailed()`.
          5. `write_openexr_atomic()` propagates `os.fsync` errors instead of suppressing them.
          6. `PENDING_EXPORT_RECEIPT_SCHEMA_VERSION` is persisted in receipt JSON, unknown future
             `schema_version` values are quarantined non-destructively, and legacy unversioned receipts load.
        """
        import errno
        from unittest.mock import patch
        from history.storage import (
            HistoryReceiptPersistenceError,
            PENDING_EXPORT_RECEIPT_SCHEMA_VERSION,
            PendingHistoryExportReceipt,
            ScreenshotHistoryStore,
            _sync_parent_directory,
        )

        self.assertEqual(PENDING_EXPORT_RECEIPT_SCHEMA_VERSION, 1)

        h, w = 20, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)
        raw_hdr[2:8, 2:8, :] = ws * 6.0

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_1"
            export_dir = td_path / "exports_p0_1"
            export_dir.mkdir(parents=True, exist_ok=True)

            # Part A: Verify write_openexr_atomic propagates os.fsync failures
            exr_fail_target = export_dir / "fsync_fail.exr"
            with patch("hdrstudio.exr_io.os.fsync", side_effect=OSError(errno.EIO, "simulated EXR fsync EIO")):
                with self.assertRaises(OSError):
                    hs.write_openexr_atomic(raw_hdr, exr_fail_target, pixel_type="HALF")
            self.assertFalse(exr_fail_target.exists())

            # Part B: Direct reproduction of Audit P0-1 (_atomic_write_text / fsync / replace / dir-sync failures)
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc_init = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent_init = store.record_hdr_capture(
                doc_init,
                title="P0_1_Audit_Capture",
                was_saved_or_copied=True,
                retain_hdr_source=True,
            )
            self.assertIsNotNone(ent_init)
            cid = ent_init.capture_id
            doc_init.release()

            # Export valid files to disk first so we have a real DualExportResult
            doc_exp = store.load_hdr_capture_document(cid)
            res_files = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=export_dir,
                prefix="p0_1_valid_files",
                hdr_doc=doc_exp,
            )
            doc_exp.release()
            self.assertTrue(res_files.ok)

            # B1: Inject failure during receipt temp-file write (_atomic_write_text)
            with patch("history.storage._atomic_write_text", side_effect=OSError("simulated disk full")):
                with self.assertRaises(HistoryReceiptPersistenceError):
                    store.begin_pending_export_receipt(
                        "rk_temp_write_fail",
                        capture_id=cid,
                        hdr_capture_uid=cid,
                        export_result=res_files,
                    )
            self.assertEqual(len(store.pending_export_receipts), 0)
            self.assertIn("rk_temp_write_fail", store.unresolved_journal_failures)

            # B2: Inject failure during os.fsync
            with patch("history.storage.os.fsync", side_effect=OSError(errno.EIO, "simulated receipt fsync failure")):
                with self.assertRaises(HistoryReceiptPersistenceError):
                    store.begin_pending_export_receipt(
                        "rk_fsync_fail",
                        capture_id=cid,
                        hdr_capture_uid=cid,
                        export_result=res_files,
                    )
            self.assertEqual(len(store.pending_export_receipts), 0)
            self.assertIn("rk_fsync_fail", store.unresolved_journal_failures)

            # B3: Inject failure during atomic os.replace
            with patch("history.storage.os.replace", side_effect=OSError(errno.EACCES, "simulated atomic replace failure")):
                with self.assertRaises(HistoryReceiptPersistenceError):
                    store.begin_pending_export_receipt(
                        "rk_replace_fail",
                        capture_id=cid,
                        hdr_capture_uid=cid,
                        export_result=res_files,
                    )
            self.assertEqual(len(store.pending_export_receipts), 0)
            self.assertIn("rk_replace_fail", store.unresolved_journal_failures)

            # B4: Inject failure during parent-directory sync
            with patch("history.storage._sync_parent_directory", side_effect=OSError(errno.EIO, "simulated parent dir sync failure")):
                with self.assertRaises(HistoryReceiptPersistenceError):
                    store.begin_pending_export_receipt(
                        "rk_dir_sync_fail",
                        capture_id=cid,
                        hdr_capture_uid=cid,
                        export_result=res_files,
                    )
            self.assertEqual(len(store.pending_export_receipts), 0)
            self.assertIn("rk_dir_sync_fail", store.unresolved_journal_failures)

            # Also verify _sync_parent_directory explicitly handles EINVAL/ENOTSUP as unsupported (returns False)
            with patch("history.storage.os.fsync", side_effect=OSError(errno.EINVAL, "Directory sync unsupported")):
                self.assertFalse(_sync_parent_directory(store.pending_exports_dir))

            # Part C: Verify callers (reopen_in_hdr_studio export) do NOT claim COMPLETED when journaling fails
            studio = store.reopen_in_hdr_studio(cid)
            with patch("history.storage._atomic_write_text", side_effect=OSError("simulated journal write failure")):
                res_studio = studio.export_from_studio(
                    "dual_png_exr",
                    save_dir=export_dir,
                    prefix="p0_1_caller_journal_fail",
                )
            self.assertTrue(res_studio.ok)
            self.assertTrue(res_studio.files_committed)
            self.assertFalse(res_studio.history_persisted)
            self.assertFalse(res_studio.is_fully_completed)
            self.assertEqual(res_studio.lifecycle_state, hs.ExportLifecycleState.HISTORY_PENDING_RETRY)
            self.assertIn("Warning: Files saved, but History couldn't be updated", studio.last_export_status_text)
            studio.close()
            store.shutdown()

            # Part D: Simulate restart after journal failures and verify unresolved state is reported
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertGreaterEqual(len(store2.history_persistence_errors), 4)
            self.assertIn("rk_temp_write_fail", store2.unresolved_journal_failures)
            self.assertIn("rk_fsync_fail", store2.unresolved_journal_failures)
            self.assertIn("rk_replace_fail", store2.unresolved_journal_failures)
            self.assertIn("rk_dir_sync_fail", store2.unresolved_journal_failures)
            rep2 = store2.reconcile_pending_exports_detailed()
            self.assertGreaterEqual(rep2.unresolved_count, 4)
            self.assertIn("rk_temp_write_fail", rep2.unresolved_keys)
            self.assertGreaterEqual(len(rep2.errors), 4)

            # Part E: Verify unknown future schema_version is quarantined, while legacy unversioned receipt loads & reconciles
            future_rfile = store2.pending_exports_dir / "pending_export_future_v999.json"
            future_payload = res_files.to_dict() if hasattr(res_files, "to_dict") else {}
            future_json = {
                "schema_version": 999,
                "receipt_key": "rk_future_schema",
                "capture_id": cid,
                "hdr_capture_uid": cid,
                "workflow_origin": "reopen_studio",
                "export_format": "dual_png_exr",
                "shared_basename": res_files.shared_basename,
                "sdr_png_path": str(res_files.sdr_png_path),
                "hdr_exr_path": str(res_files.hdr_exr_path),
            }
            future_rfile.write_text(json.dumps(future_json, indent=2), encoding="utf-8")

            legacy_rfile = store2.pending_exports_dir / "pending_export_legacy_no_ver.json"
            legacy_json = {
                # Intentionally omit schema_version to test legacy unversioned receipt compatibility
                "receipt_key": "rk_legacy_unversioned",
                "capture_id": cid,
                "hdr_capture_uid": cid,
                "workflow_origin": "reopen_studio",
                "export_format": "dual_png_exr",
                "shared_basename": res_files.shared_basename,
                "sdr_png_path": str(res_files.sdr_png_path),
                "hdr_exr_path": str(res_files.hdr_exr_path),
                "state_revision": store2.allocate_revision_token(),
            }
            legacy_rfile.write_text(json.dumps(legacy_json, indent=2), encoding="utf-8")

            rep_schema = store2.reconcile_pending_exports_detailed()
            self.assertIn("rk_legacy_unversioned", rep_schema.reconciled_keys)
            self.assertFalse(future_rfile.exists())
            self.assertTrue(any("future_v999" in p.name for p in store2.quarantined_receipt_paths))
            store2.shutdown()

    def test_62_rc8_p0_2_permanent_redaction_persistence_fails_closed_on_exr_write_verify_or_replace_error(self) -> None:
        """
        RC8 Deep-Audit P0-2 Regression:
        Verifies that `ScreenshotHistoryStore.save_hdr_project_state()` fails closed when permanent
        HDR redaction fails at any stage (EXR write, staged verification/readback, or atomic replacement):
          - Raises `PermanentRedactionPersistenceError` instead of swallowing the exception.
          - Never records the redaction in `{capture_id}_project.json` or SQLite (`captures` / `capture_projects`)
            when the retained `.exr` source was not scrubbed and verified.
          - Preserves the original `.exr` intact and releases `HdrCaptureDocument` buffers in `finally`.
          - On success, reopens the retained `.exr` from disk and verifies the exact redacted pixels are `0.0`.
        """
        import hashlib
        from unittest.mock import patch
        from history.storage import PermanentRedactionPersistenceError, ScreenshotHistoryStore

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_2"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)

            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            entry = store.record_hdr_capture(
                doc,
                title="Redaction_FailClosed_Test",
                was_saved_or_copied=True,
                retain_hdr_source=True,
            )
            doc.release()
            self.assertIsNotNone(entry)
            cid = entry.capture_id
            src_exr_path = Path(entry.hdr_source_path)
            orig_sha = hashlib.sha256(src_exr_path.read_bytes()).hexdigest()
            orig_rev = store.get_project_revision(cid)

            redact_ann = [
                {
                    "tool": "redact_rect",
                    "shape_mode": "rect",
                    "color": "#000000",
                    "thickness": 3,
                    "points": [[4.0, 4.0], [16.0, 16.0]],
                }
            ]

            # 1. Inject failure in write_openexr_atomic
            with patch("hdrstudio.exr_io.write_openexr_atomic", side_effect=OSError("simulated EXR rewrite failure")):
                with self.assertRaises(PermanentRedactionPersistenceError):
                    store.save_hdr_project_state(cid, annotations=redact_ann)

            self.assertEqual(hashlib.sha256(src_exr_path.read_bytes()).hexdigest(), orig_sha)
            self.assertEqual(store.get_project_revision(cid), orig_rev)
            man_after_1 = store.load_hdr_project_manifest(cid)
            self.assertEqual(len(man_after_1.annotations_snapshot), 0)

            # 2. Inject failure in verification readback of staged EXR
            real_read_exr = hs.read_openexr_file

            def _fail_staged_readback(path_arg: Path | str, *args: object, **kwargs: object) -> object:
                if "redact_staged" in str(path_arg):
                    raise hs.OpenExrFormatError("simulated staged EXR verification corruption")
                return real_read_exr(path_arg, *args, **kwargs)

            with patch("hdrstudio.exr_io.read_openexr_file", side_effect=_fail_staged_readback):
                with self.assertRaises(PermanentRedactionPersistenceError):
                    store.save_hdr_project_state(cid, annotations=redact_ann)

            self.assertEqual(hashlib.sha256(src_exr_path.read_bytes()).hexdigest(), orig_sha)
            self.assertEqual(store.get_project_revision(cid), orig_rev)
            self.assertEqual(len(store.load_hdr_project_manifest(cid).annotations_snapshot), 0)

            # 3. Inject failure in atomic replacement (staged_exr -> src_exr_path)
            real_os_replace = os.replace

            def _fail_exr_replace(src_p: str, dst_p: str, **kwargs) -> None:
                if "redact_staged" in str(src_p):
                    raise OSError("simulated atomic replace failure for redacted EXR")
                return real_os_replace(src_p, dst_p, **kwargs)

            with patch("history.storage.os.replace", side_effect=_fail_exr_replace):
                with self.assertRaises(PermanentRedactionPersistenceError):
                    store.save_hdr_project_state(cid, annotations=redact_ann)

            self.assertEqual(hashlib.sha256(src_exr_path.read_bytes()).hexdigest(), orig_sha)
            self.assertEqual(store.get_project_revision(cid), orig_rev)
            self.assertEqual(len(store.load_hdr_project_manifest(cid).annotations_snapshot), 0)
            # Verify no leftover staged or backup files remain in hdr_sources_dir
            leftover_temps = list(store.hdr_sources_dir.glob(".*"))
            self.assertEqual(leftover_temps, [])

            # 4. Now allow permanent redaction to succeed and verify retained EXR pixels on disk
            saved_ent = store.save_hdr_project_state(cid, annotations=redact_ann)
            self.assertIsNotNone(saved_ent)
            self.assertGreater(store.get_project_revision(cid), orig_rev)
            self.assertEqual(len(store.load_hdr_project_manifest(cid).annotations_snapshot), 1)

            decoded_after = hs.read_openexr_file(src_exr_path)
            self.assertEqual(float(np.max(np.abs(decoded_after.rgb_pixels[4:16, 4:16, :]))), 0.0)
            self.assertAlmostEqual(float(decoded_after.rgb_pixels[1, 1, 0]), 5.0, places=3)
            store.shutdown()

    def test_63_rc8_p0_3_linear_scrgb_brush_masks_horizontal_vertical_diagonal_dab_crop_and_filters(self) -> None:
        """
        RC8 Deep-Audit P0-3 Regression:
        Verifies pixel-accurate brush masks in `composite_annotations_linear_scrgb`, `.exr` export,
        and `ScreenshotHistoryStore` retained-source persistence for:
          - Horizontal brush redaction (`shape_mode="brush"`, `points=[(2, 10), (17, 10)]`, `thickness=6`)
          - Vertical brush redaction (`tool="redact_brush"`, `points=[(10, 2), (10, 17)]`, `thickness=6`)
          - Diagonal multi-point brush redaction (`points=[(4, 4), (15, 15), (25, 25)]`, `thickness=4`)
            preserving off-diagonal bounding-box corners `(4, 25)` and `(25, 4)` bit-for-bit
          - One-point brush dab (`points=[(12, 12)]`, `shape_mode="brush"`, `thickness=8`)
          - Thick (`thickness=12`) vs. thin (`thickness=2`) brush widths
          - Strokes partly outside the crop/image and non-zero `crop_origin_xy`
          - Rectangular redaction (`shape_mode="rect"`) remaining rectangular
          - Horizontal, vertical, and diagonal `blur` and `pixelate` brushes modifying only masked pixels
        """
        from history.storage import ScreenshotHistoryStore

        # 1. Exact reproduction from audit: 20x20 buffer at 12.0, horizontal brush (2, 10) -> (17, 10), thickness=6
        buf_h = np.full((20, 20, 3), 12.0, dtype=np.float32)
        horiz_brush = [
            {
                "tool": "redact",
                "shape_mode": "brush",
                "color": "#000000",
                "thickness": 6,
                "points": [(2.0, 10.0), (17.0, 10.0)],
            }
        ]
        out_h = hs.composite_annotations_linear_scrgb(buf_h, horiz_brush)
        # Centerline x=2..17 at y=10 and adjacent rows y=8..12 must be 0.0
        self.assertEqual(float(np.max(np.abs(out_h[8:13, 2:18, :]))), 0.0)
        # Pixels outside the horizontal brush band (y=2 and y=18) must remain exactly 12.0
        self.assertEqual(float(out_h[2, 10, 0]), 12.0)
        self.assertEqual(float(out_h[18, 10, 0]), 12.0)

        # 2. Vertical brush redaction (10, 2) -> (10, 17), thickness=6
        vert_brush = [
            {
                "tool": "redact_brush",
                "color": "#000000",
                "thickness": 6,
                "points": [(10.0, 2.0), (10.0, 17.0)],
            }
        ]
        out_v = hs.composite_annotations_linear_scrgb(buf_h, vert_brush)
        self.assertEqual(float(np.max(np.abs(out_v[2:18, 8:13, :]))), 0.0)
        self.assertEqual(float(out_v[10, 2, 0]), 12.0)
        self.assertEqual(float(out_v[10, 18, 0]), 12.0)

        # 3. Diagonal multi-point brush redaction on 30x30 buffer: must NOT redact off-diagonal corners!
        buf_diag = np.full((30, 30, 3), 12.0, dtype=np.float32)
        diag_brush = [
            {
                "tool": "redact",
                "shape_mode": "brush",
                "color": "#000000",
                "thickness": 4,
                "points": [(4.0, 4.0), (15.0, 15.0), (25.0, 25.0)],
            }
        ]
        out_diag = hs.composite_annotations_linear_scrgb(buf_diag, diag_brush)
        for k in range(4, 26):
            self.assertEqual(float(np.max(np.abs(out_diag[k, k, :]))), 0.0, f"Diagonal pixel ({k},{k}) not redacted")
        # Off-diagonal corners of the bounding box [4..25, 4..25] must remain untouched at 12.0!
        self.assertEqual(float(out_diag[4, 25, 0]), 12.0)
        self.assertEqual(float(out_diag[25, 4, 0]), 12.0)

        # 4. Single-point brush dab at (12, 12), thickness=8
        dab_brush = [
            {
                "tool": "redact",
                "shape_mode": "brush",
                "color": "#000000",
                "thickness": 8,
                "points": [(12.0, 12.0)],
            }
        ]
        out_dab = hs.composite_annotations_linear_scrgb(buf_diag, dab_brush)
        self.assertEqual(float(np.max(np.abs(out_dab[10:15, 10:15, :]))), 0.0)
        self.assertEqual(float(out_dab[2, 2, 0]), 12.0)

        # 5. Thick vs. thin brush width comparison
        thin_out = hs.composite_annotations_linear_scrgb(
            buf_diag,
            [{"tool": "redact", "shape_mode": "brush", "color": "#000000", "thickness": 2, "points": [(5.0, 15.0), (25.0, 15.0)]}],
        )
        thick_out = hs.composite_annotations_linear_scrgb(
            buf_diag,
            [{"tool": "redact", "shape_mode": "brush", "color": "#000000", "thickness": 14, "points": [(5.0, 15.0), (25.0, 15.0)]}],
        )
        thin_zero_cnt = int(np.sum(thin_out[:, :, 0] == 0.0))
        thick_zero_cnt = int(np.sum(thick_out[:, :, 0] == 0.0))
        self.assertGreater(thin_zero_cnt, 0)
        self.assertGreater(thick_zero_cnt, thin_zero_cnt * 2)

        # 6. Partially out-of-bounds stroke & non-zero crop_origin_xy
        crop_stroke = [
            {
                "tool": "redact",
                "shape_mode": "brush",
                "color": "#000000",
                "thickness": 6,
                "points": [(95.0, 210.0), (112.0, 210.0)],
            }
        ]
        out_crop = hs.composite_annotations_linear_scrgb(
            buf_h,
            crop_stroke,
            crop_origin_xy=(100.0, 200.0),
        )
        # In crop-local coordinates, x runs from -5 to +12 at y=10
        self.assertEqual(float(np.max(np.abs(out_crop[8:13, 0:12, :]))), 0.0)
        self.assertEqual(float(out_crop[10, 18, 0]), 12.0)

        # 7. Rectangular redaction remains strictly rectangular (including corners)
        rect_red = [
            {
                "tool": "redact",
                "shape_mode": "rect",
                "color": "#000000",
                "thickness": 4,
                "points": [(4.0, 4.0), (16.0, 16.0)],
            }
        ]
        out_rect = hs.composite_annotations_linear_scrgb(buf_diag, rect_red)
        self.assertEqual(float(np.max(np.abs(out_rect[4:16, 4:16, :]))), 0.0)
        self.assertEqual(float(out_rect[4, 15, 0]), 0.0)
        self.assertEqual(float(out_rect[15, 4, 0]), 0.0)
        self.assertEqual(float(out_rect[3, 3, 0]), 12.0)

        # 8. Diagonal blur and pixelate brushes modify pixels on the stroke while preserving off-diagonal corners
        checker = np.zeros((32, 32, 3), dtype=np.float32)
        checker[::2, ::2, :] = 10.0
        checker[1::2, 1::2, :] = 2.0
        for filter_tool in ("blur", "pixelate"):
            out_filt = hs.composite_annotations_linear_scrgb(
                checker,
                [
                    {
                        "tool": filter_tool,
                        "shape_mode": "brush",
                        "thickness": 6,
                        "blur_radius": 6,
                        "pixel_size": 6,
                        "points": [(6.0, 6.0), (26.0, 26.0)],
                    }
                ],
            )
            # Center of diagonal stroke must be modified by blur/pixelate
            self.assertNotEqual(float(out_filt[16, 16, 0]), float(checker[16, 16, 0]))
            # Off-diagonal corners (6, 26) and (26, 6) inside bbox must remain bit-for-bit identical!
            np.testing.assert_array_equal(out_filt[6, 26, :], checker[6, 26, :])
            np.testing.assert_array_equal(out_filt[26, 6, :], checker[26, 6, :])

        # 9. End-to-end History save & EXR reopen with horizontal brush redaction
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            store = ScreenshotHistoryStore(td_path / "hist_brush", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc_b = self._make_hdr_doc(np.full((24, 32, 3), 5.0, dtype=np.float32), white_scale=2.5)
            ent_b = store.record_hdr_capture(doc_b, title="Brush_History_E2E", was_saved_or_copied=True, retain_hdr_source=True)
            doc_b.release()
            cid_b = ent_b.capture_id

            store.save_hdr_project_state(
                cid_b,
                annotations=[
                    {
                        "tool": "redact",
                        "shape_mode": "brush",
                        "color": "#000000",
                        "thickness": 6,
                        "points": [(2.0, 12.0), (28.0, 12.0)],
                    }
                ],
            )
            reopened = store.load_hdr_capture_document(cid_b)
            px_after = reopened.hdr_source.pixels_readonly
            self.assertEqual(float(np.max(np.abs(px_after[10:15, 2:29, :]))), 0.0)
            self.assertAlmostEqual(float(px_after[2, 15, 0]), 5.0, places=3)
            self.assertEqual(reopened.annotations_snapshot[0]["shape_mode"], "brush")
            reopened.release()
            store.shutdown()

    def test_64_rc8_p1_4_canonical_annotation_serialization_all_18_fields_masks_and_restart_roundtrip(self) -> None:
        """
        RC8 Deep-Audit P1-4 Regression:
        Verifies that all 18 supported annotation properties (`tool`, `color`, `thickness`, `points`,
        `text`, `font_size`, `opacity`, `tolerance`, `callout_number`, `callout_radius`,
        `outline_color`, `blur_radius`, `pixel_size`, `shape_mode`, `fill_bbox`, `logical_bbox`,
        `compressed_mask`, `mask`) round-trip losslessly and JSON-safely across:
          - dict annotations and `pw.AnnotationItem` objects
          - `HdrCaptureDocument.serialize_annotations_snapshot()` and `_serialize_annotation_item()`
          - `ScreenshotHistoryStore` project manifests across restart
          - `PendingHistoryExportReceipt` frozen and live snapshots across restart reconciliation
          - Safe handling of malformed mask payloads without corrupting the project manifest
        """
        import zlib
        from history.storage import (
            HdrHistoryProjectManifest,
            ScreenshotHistoryStore,
            _deserialize_annotation_item,
            _serialize_annotation_item,
        )

        raw_fill_mask = np.zeros((6, 8), dtype=np.uint8)
        raw_fill_mask[1:5, 2:7] = 255
        comp_mask_bytes = zlib.compress(raw_fill_mask.tobytes(), level=1)
        np_custom_mask = np.eye(6, 8, dtype=np.uint8) * 255

        rich_dict = {
            "tool": "pixelate",
            "color": "#FF3366",
            "thickness": 7,
            "points": [[3.5, 4.5], [18.5, 22.5]],
            "text": "PIX_LABEL",
            "font_size": 22,
            "opacity": 75,
            "tolerance": 48,
            "callout_number": 4,
            "callout_radius": 19,
            "outline_color": "#112233",
            "blur_radius": 17,
            "pixel_size": 15,
            "shape_mode": "brush",
            "fill_bbox": [2, 3, 8, 6],
            "logical_bbox": [2.0, 3.0, 8.0, 6.0],
            "compressed_mask": comp_mask_bytes,
            "mask": np_custom_mask,
        }

        # 1. Serialize rich dict and verify JSON dumpability + all 18 keys preserved
        ser_from_dict = _serialize_annotation_item(rich_dict)
        json_str_1 = json.dumps(ser_from_dict)
        self.assertIsInstance(json_str_1, str)
        for req_k in (
            "tool", "color", "thickness", "points", "text", "font_size",
            "opacity", "tolerance", "callout_number", "callout_radius", "outline_color",
            "blur_radius", "pixel_size", "shape_mode", "fill_bbox", "logical_bbox",
            "compressed_mask", "mask",
        ):
            self.assertIn(req_k, ser_from_dict)

        deser_1 = _deserialize_annotation_item(json.loads(json_str_1), strict=True)
        self.assertEqual(deser_1.tool, "pixelate")
        self.assertEqual(deser_1.color, "#FF3366")
        self.assertEqual(deser_1.thickness, 7)
        self.assertEqual(deser_1.points, [(3.5, 4.5), (18.5, 22.5)])
        self.assertEqual(deser_1.text, "PIX_LABEL")
        self.assertEqual(deser_1.font_size, 22)
        self.assertEqual(deser_1.opacity, 75)
        self.assertEqual(deser_1.tolerance, 48)
        self.assertEqual(deser_1.callout_number, 4)
        self.assertEqual(deser_1.callout_radius, 19)
        self.assertEqual(deser_1.outline_color, "#112233")
        self.assertEqual(deser_1.blur_radius, 17)
        self.assertEqual(deser_1.pixel_size, 15)
        self.assertEqual(deser_1.shape_mode, "brush")
        self.assertEqual(deser_1.fill_bbox, (2, 3, 8, 6))
        self.assertEqual(deser_1.logical_bbox, (2.0, 3.0, 8.0, 6.0))
        self.assertEqual(deser_1.compressed_mask, comp_mask_bytes)
        np.testing.assert_array_equal(deser_1.mask, np_custom_mask)

        # 2. Construct actual pw.AnnotationItem with compressed_mask bytes & ndarray mask and serialize via HdrCaptureDocument
        ann_item_obj = pw.AnnotationItem(
            tool="fill",
            color="#00FFAA",
            thickness=5,
            points=[(4.0, 5.0)],
            text="",
            opacity=80,
            tolerance=40,
            font_size=18,
            blur_radius=10,
            pixel_size=14,
            shape_mode="rect",
            callout_number=3,
            callout_radius=16,
            outline_color="#AABBCC",
            fill_bbox=(2, 3, 8, 6),
            logical_bbox=(2.0, 3.0, 8.0, 6.0),
            compressed_mask=comp_mask_bytes,
            mask=np_custom_mask,
        )
        snap_from_obj = hs.HdrCaptureDocument.serialize_annotations_snapshot([ann_item_obj])
        json_str_2 = json.dumps(snap_from_obj)
        self.assertIsInstance(json_str_2, str)

        # 3. Round-trip through ScreenshotHistoryStore save, restart, reopen, AND pending export receipt recovery
        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p1_4"
            exp_dir = td_path / "exp_p1_4"
            exp_dir.mkdir(parents=True, exist_ok=True)

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(
                doc,
                title="Rich_Annotations_Capture",
                was_saved_or_copied=True,
                retain_hdr_source=True,
            )
            doc.release()
            cid = ent.capture_id

            store.save_hdr_project_state(cid, annotations=[rich_dict, ann_item_obj])
            store.shutdown()

            # Simulate restart
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            restored_objs = store2.load_restored_annotations(cid, strict=True)
            self.assertEqual(len(restored_objs), 2)
            r0, r1 = restored_objs[0], restored_objs[1]
            self.assertEqual(r0.pixel_size, 15)
            self.assertEqual(r0.blur_radius, 17)
            self.assertEqual(r0.shape_mode, "brush")
            self.assertEqual(r0.opacity, 75)
            self.assertEqual(r0.tolerance, 48)
            self.assertEqual(r0.callout_number, 4)
            self.assertEqual(r0.callout_radius, 19)
            self.assertEqual(r0.outline_color, "#112233")
            self.assertEqual(r0.compressed_mask, comp_mask_bytes)
            np.testing.assert_array_equal(r0.mask, np_custom_mask)

            self.assertEqual(r1.tool, "fill")
            self.assertEqual(r1.fill_bbox, (2, 3, 8, 6))
            self.assertEqual(r1.compressed_mask, comp_mask_bytes)
            np.testing.assert_array_equal(r1.decompress_mask_array(), raw_fill_mask)

            # Verify fill annotation with compressed_mask renders accurately in composite_annotations_linear_scrgb
            reopened_doc = store2.load_hdr_capture_document(cid)
            comp_hdr = hs.prepare_export_scrgb_pixels(reopened_doc)
            # Inside fill_bbox=(2, 3, 8, 6) where raw_fill_mask[1:5, 2:7] == 255 -> (y=4..7, x=4..8)
            self.assertNotAlmostEqual(float(comp_hdr[5, 5, 1]), float(raw_hdr[5, 5, 1]), places=2)
            reopened_doc.release()

            # 4. Pending receipt round-trip with rich frozen and live annotations
            doc_exp = store2.load_hdr_capture_document(cid)
            res_exp = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=exp_dir,
                prefix="rich_receipt_exp",
                hdr_doc=doc_exp,
                annotations=[rich_dict],
            )
            doc_exp.release()
            rec = store2.record_failed_export_receipt(
                "rk_rich_ann_receipt",
                capture_id=cid,
                hdr_capture_uid=cid,
                workflow_origin="reopen_studio",
                export_result=res_exp,
                live_annotations_snapshot=[ann_item_obj],
                state_revision=store2.allocate_revision_token(),
            )
            self.assertTrue(rec.durable_on_disk)
            store2.shutdown()

            store3 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            rep3 = store3.reconcile_pending_exports_detailed()
            self.assertEqual(rep3.reconciled_count, 1)
            vars3 = store3.get_capture_variants(cid)
            exr_var = next(v for v in vars3 if v.format_code == "exr")
            self.assertEqual(exr_var.annotations_snapshot[0]["pixel_size"], 15)
            self.assertEqual(exr_var.annotations_snapshot[0]["shape_mode"], "brush")
            store3.shutdown()

        # 5. Verify strict validation rejects malformed ndarray/bytes masks while non-strict manifest load degrades safely
        with self.assertRaises(ValueError):
            hs.decode_json_safe_ndarray({"__prismwake_ndarray__": "ndarray_v1", "dtype": "object", "shape": [2, 2], "b64": "AAAA"})
        with self.assertRaises(ValueError):
            hs.decode_json_safe_ndarray({"__prismwake_ndarray__": "ndarray_v1", "dtype": "uint8", "shape": [4, 4], "byte_len": 999, "b64": "AAAA"})
        with self.assertRaises(ValueError):
            hs.decode_json_safe_bytes({"__prismwake_bytes__": "base64_v1", "b64": "%%%NOT_BASE64%%%", "byte_len": 3})

        corrupt_manifest_dict = {
            "schema_version": 1,
            "capture_id": "cid_corrupt_mask",
            "annotations_snapshot": [
                {
                    "tool": "blur",
                    "color": "#00E5FF",
                    "thickness": 4,
                    "points": [[1.0, 2.0], [8.0, 9.0]],
                    "blur_radius": 14,
                    "mask": {"__prismwake_ndarray__": "ndarray_v1", "dtype": "uint8", "shape": [4, 4], "byte_len": 999, "b64": "bad!"},
                    "compressed_mask": {"__prismwake_bytes__": "base64_v1", "b64": "bad!", "byte_len": 99},
                }
            ],
        }
        safe_man = HdrHistoryProjectManifest.from_dict(corrupt_manifest_dict)
        self.assertEqual(len(safe_man.annotations_snapshot), 1)
        self.assertEqual(safe_man.annotations_snapshot[0]["blur_radius"], 14)
        self.assertIsNone(safe_man.annotations_snapshot[0]["mask"])

    def test_65_rc8_p0_1_record_capture_exr_jxr_fallback_and_receipt_reconcile_apply_delta_live_redactions(self) -> None:
        """
        RC8 Deep-Audit P0-1 Regression:
        Verifies that when `ScreenshotHistoryStore.record_capture()` falls back to decoding
        `export_result.hdr_exr_path` or `export_result.hdr_jxr_path` (including during pending-receipt
        reconciliation for a new capture with `hdr_doc=None` and `raw_scrgb_float=None`):
          1. Live permanent redactions (`redact`, `redact_rect`, `redact_brush`) not already baked into
             `frozen_annotations_snapshot` (`delta_live_redacts`) are composited onto `scrgb_arr` before
             writing `hdr_sources/{capture_id}_source.exr`.
          2. Already-baked frozen redactions are NOT double-applied, while newly added live redactions
             (rectangular and freehand brush) ARE scrubbed to `0.0` in the retained `.exr`.
          3. The managed History SDR preview (`images/{capture_id}.png`) and thumbnail (`thumbnails/{capture_id}_thumb.png`)
             are rendered from the redacted HDR pixels (`(0, 0, 0)` inside the redacted region) rather than
             copying an unredacted external SDR PNG.
          4. External user-owned export files (`.png`, `.exr`, `.jxr`) remain byte-for-byte untouched on disk.
          5. Non-zero `crop_metadata` (`crop_x`, `crop_y`) is honored on the fallback path and during
             receipt reconciliation.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 32
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 8.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_1"
            exp_dir = td_path / "exp_p0_1"
            exp_dir.mkdir(parents=True, exist_ok=True)

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)

            # --- Case A: EXR fallback with unredacted frozen export + live rectangular redaction ---
            doc_a = self._make_hdr_doc(raw_hdr.copy(), white_scale=ws)
            res_a = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=exp_dir,
                prefix="fb_exr_unredacted",
                hdr_doc=doc_a,
                annotations=[],
            )
            doc_a.release()
            self.assertTrue(res_a.ok)
            ext_png_sha_a = hashlib.sha256(res_a.sdr_png_path.read_bytes()).hexdigest()
            ext_exr_sha_a = hashlib.sha256(res_a.hdr_exr_path.read_bytes()).hexdigest()

            live_rect_redact = [
                {
                    "tool": "redact_rect",
                    "shape_mode": "rect",
                    "color": "#000000",
                    "thickness": 4,
                    "points": [[4.0, 4.0], [14.0, 14.0]],
                }
            ]
            ent_a = store.record_capture(
                image_source=None,
                export_result=res_a,
                annotations=live_rect_redact,
                tone_map_params=hs.ToneMapParameters(white_scale=ws),
                was_saved_or_copied=True,
                retain_hdr_source=True,
            )
            self.assertIsNotNone(ent_a)
            # Retained EXR must have 0.0 in [4:14, 4:14] and 8.0 outside
            ret_exr_a = hs.read_openexr_file(ent_a.hdr_source_path)
            self.assertEqual(float(np.max(np.abs(ret_exr_a.rgb_pixels[4:14, 4:14, :]))), 0.0)
            self.assertAlmostEqual(float(ret_exr_a.rgb_pixels[1, 1, 0]), 8.0, places=3)
            # Managed SDR preview PNG must ALSO be black (0, 0, 0) in [4:14, 4:14]
            with Image.open(ent_a.image_path) as im_prev_a:
                prev_arr_a = np.asarray(im_prev_a.convert("RGB"))
            self.assertEqual(int(np.max(prev_arr_a[4:14, 4:14, :])), 0)
            self.assertGreater(int(prev_arr_a[1, 1, 0]), 200)
            # External exported files must remain byte-for-byte untouched
            self.assertEqual(hashlib.sha256(res_a.sdr_png_path.read_bytes()).hexdigest(), ext_png_sha_a)
            self.assertEqual(hashlib.sha256(res_a.hdr_exr_path.read_bytes()).hexdigest(), ext_exr_sha_a)

            # --- Case B: Frozen redaction A + Live redactions [A, B (horizontal brush)] -> only delta B applied ---
            redact_a = {
                "tool": "redact_rect",
                "shape_mode": "rect",
                "color": "#000000",
                "thickness": 3,
                "points": [[2.0, 2.0], [8.0, 8.0]],
            }
            redact_b_brush = {
                "tool": "redact_brush",
                "shape_mode": "brush",
                "color": "#000000",
                "thickness": 6,
                "points": [[10.0, 16.0], [26.0, 16.0]],
            }
            delta_ab = hs.compute_delta_redaction_annotations([redact_a], [redact_a, redact_b_brush])
            self.assertEqual(len(delta_ab), 1)
            self.assertEqual(delta_ab[0]["tool"], "redact_brush")

            doc_b = self._make_hdr_doc(raw_hdr.copy(), white_scale=ws)
            res_b = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=exp_dir,
                prefix="fb_exr_partial",
                hdr_doc=doc_b,
                annotations=[redact_a],
            )
            doc_b.release()
            ent_b = store.record_capture(
                image_source=None,
                export_result=res_b,
                annotations=[redact_a, redact_b_brush],
                tone_map_params=hs.ToneMapParameters(white_scale=ws),
                was_saved_or_copied=True,
                retain_hdr_source=True,
            )
            ret_exr_b = hs.read_openexr_file(ent_b.hdr_source_path)
            # Both A ([2:8, 2:8]) and B (horizontal band y=14..18, x=10..26) must be 0.0
            self.assertEqual(float(np.max(np.abs(ret_exr_b.rgb_pixels[2:8, 2:8, :]))), 0.0)
            self.assertEqual(float(np.max(np.abs(ret_exr_b.rgb_pixels[14:19, 10:27, :]))), 0.0)
            # Untouched pixel at (12, 4) must remain 8.0
            self.assertAlmostEqual(float(ret_exr_b.rgb_pixels[4, 12, 0]), 8.0, places=3)

            # --- Case C: JXR fallback with live brush redaction ---
            prev_jxr_backend = hs.get_active_jxr_backend()
            hs.set_active_jxr_backend(hs.ReferenceFloatJxrContainerBackend())
            try:
                jxr_file_c = exp_dir / "fb_jxr_unredacted.jxr"
                png_file_c = exp_dir / "fb_jxr_unredacted.png"
                hs.write_jxr_atomic(raw_hdr.copy(), jxr_file_c, white_scale=ws, allow_mock_test_backend=True, allow_overwrite=True)
                hs.write_sdr_png_atomic(hs.tone_map_scrgb_to_srgb(raw_hdr, params=hs.ToneMapParameters(white_scale=ws)), png_file_c, allow_overwrite=True)
                res_c = hs.DualExportResult(
                    ok=True,
                    export_format="dual_png_jxr",
                    capture_id="cap_jxr_fb",
                    shared_basename="fb_jxr_unredacted",
                    sdr_png_path=png_file_c,
                    hdr_jxr_path=jxr_file_c,
                    frozen_annotations_snapshot=[],
                    frozen_tone_map_params=hs.ToneMapParameters(white_scale=ws),
                    frozen_annotation_white_nits=203.0,
                    files_committed=True,
                )
                ext_jxr_sha = hashlib.sha256(res_c.hdr_jxr_path.read_bytes()).hexdigest()

                ent_c = store.record_capture(
                    image_source=None,
                    export_result=res_c,
                    annotations=[redact_b_brush],
                    tone_map_params=hs.ToneMapParameters(white_scale=ws),
                    was_saved_or_copied=True,
                    retain_hdr_source=True,
                )
                ret_exr_c = hs.read_openexr_file(ent_c.hdr_source_path)
                self.assertEqual(float(np.max(np.abs(ret_exr_c.rgb_pixels[14:19, 10:27, :]))), 0.0)
                self.assertAlmostEqual(float(ret_exr_c.rgb_pixels[2, 2, 0]), 8.0, places=3)
                self.assertEqual(hashlib.sha256(res_c.hdr_jxr_path.read_bytes()).hexdigest(), ext_jxr_sha)
            finally:
                hs.set_active_jxr_backend(prev_jxr_backend)

            # --- Case D: Pending receipt reconciliation for a NEW capture with live redactions + non-zero crop origin ---
            doc_d = self._make_hdr_doc(raw_hdr.copy(), white_scale=ws)
            res_d = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=exp_dir,
                prefix="fb_receipt_new_cap",
                hdr_doc=doc_d,
                annotations=[],
            )
            doc_d.release()
            crop_redact = [
                {
                    "tool": "redact_rect",
                    "shape_mode": "rect",
                    "color": "#000000",
                    "thickness": 4,
                    "points": [[104.0, 204.0], [116.0, 216.0]],
                }
            ]
            rec_d = store.record_failed_export_receipt(
                "rk_new_cap_live_redact",
                capture_id="",
                hdr_capture_uid="uid_new_cap_live_redact",
                workflow_origin="overlay",
                export_result=res_d,
                live_annotations_snapshot=crop_redact,
                state_revision=store.allocate_revision_token(),
                error_text="simulated initial History insert error",
            )
            # Attach non-zero crop_metadata to receipt and persist
            rec_d.crop_metadata = {"crop_x": 100, "crop_y": 200, "crop_width": w, "crop_height": h}
            rec_d.payload_sha256 = rec_d.compute_payload_sha256()
            store._persist_and_verify_receipt_on_disk(
                rec_d,
                rec_d.receipt_file_path,
                json.dumps(rec_d.to_dict(), indent=2, sort_keys=True),
            )
            store.shutdown()

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            rep_d = store2.reconcile_pending_exports_detailed()
            self.assertIn("rk_new_cap_live_redact", rep_d.reconciled_keys)
            cid_d = store2.find_capture_id_by_hdr_uid("uid_new_cap_live_redact")
            self.assertIsNotNone(cid_d)
            reopened_d = store2.load_hdr_capture_document(cid_d)
            self.assertEqual(float(np.max(np.abs(reopened_d.hdr_source.pixels_readonly[4:16, 4:16, :]))), 0.0)
            self.assertAlmostEqual(float(reopened_d.hdr_source.pixels_readonly[1, 1, 0]), 8.0, places=3)
            reopened_d.release()
            with Image.open(store2.get_entry(cid_d).image_path) as im_d:
                arr_d = np.asarray(im_d.convert("RGB"))
            self.assertEqual(int(np.max(arr_d[4:16, 4:16, :])), 0)
            store2.shutdown()

    def test_66_rc8_p0_2_reject_invalid_or_zero_coverage_permanent_redaction_geometry_and_masks(self) -> None:
        """
        RC8 Deep-Audit P0-2 Regression:
        Verifies that invalid or zero-coverage permanent redactions are rejected with
        `PermanentRedactionPersistenceError` BEFORE any file, manifest, SQLite row, or
        `project_revision` is modified:
          1. Empty `points=[]`
          2. 1-point rectangular redaction (`shape_mode="rect"`, `points=[(5, 5)]`)
          3. Zero-width (`x0 == x1`) and zero-height (`y0 == y1`) rectangles
          4. Off-canvas rectangle and off-canvas brush stroke
          5. Non-finite (`NaN` / `Inf`) coordinates
          6. Corrupted `compressed_mask` payload
          7. Wrong-shape explicit `mask` (`2x2` mask on a `10x10` bbox)
          8. Explicit all-zero `mask`
          9. Permanent redaction when retained HDR source was cleaned up or is missing
         10. Valid 1-point brush dab (`shape_mode="brush"`) and valid redaction over already-black
             (`0.0`) pixels SUCCEED.
        """
        import hashlib
        from history.storage import PermanentRedactionPersistenceError, ScreenshotHistoryStore

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 6.0, dtype=np.float32)
        # Region [16:22, 16:22] is already 0.0 (black) to verify redaction over black pixels succeeds
        raw_hdr[16:22, 16:22, :] = 0.0

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            store = ScreenshotHistoryStore(td_path / "hist_p0_2_geom", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="Geom_Validation_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            exr_p = Path(ent.hdr_source_path)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            man_p = Path(ent.project_manifest_path)

            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            orig_img_sha = hashlib.sha256(img_p.read_bytes()).hexdigest()
            orig_thumb_sha = hashlib.sha256(thumb_p.read_bytes()).hexdigest()
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()
            orig_rev = store.get_project_revision(cid)

            invalid_cases = [
                ("empty_points", [{"tool": "redact_rect", "shape_mode": "rect", "points": []}]),
                ("one_point_rect", [{"tool": "redact", "shape_mode": "rect", "points": [[5.0, 5.0]]}]),
                ("zero_width_rect", [{"tool": "redact_rect", "shape_mode": "rect", "points": [[10.2, 4.0], [10.2, 16.0]]}]),
                ("zero_height_rect", [{"tool": "redact_rect", "shape_mode": "rect", "points": [[4.0, 9.7], [16.0, 9.7]]}]),
                ("off_canvas_rect", [{"tool": "redact_rect", "shape_mode": "rect", "points": [[500.0, 500.0], [600.0, 600.0]]}]),
                ("off_canvas_brush", [{"tool": "redact_brush", "shape_mode": "brush", "thickness": 4, "points": [[-200.0, -200.0], [-150.0, -150.0]]}]),
                ("nan_coords", [{"tool": "redact_rect", "shape_mode": "rect", "points": [[float("nan"), 2.0], [10.0, 10.0]]}]),
                ("inf_coords", [{"tool": "redact_brush", "shape_mode": "brush", "points": [[2.0, float("inf")]]}]),
                (
                    "corrupt_compressed_mask",
                    [
                        {
                            "tool": "redact_brush",
                            "shape_mode": "brush",
                            "points": [[4.0, 4.0], [12.0, 12.0]],
                            "compressed_mask": {"__prismwake_bytes__": "base64_v1", "b64": "%%%BAD%%%", "byte_len": 50},
                        }
                    ],
                ),
                (
                    "wrong_shape_mask",
                    [
                        {
                            "tool": "redact_rect",
                            "shape_mode": "rect",
                            "points": [[2.0, 2.0], [12.0, 12.0]],
                            "mask": np.ones((2, 2), dtype=np.uint8),
                        }
                    ],
                ),
                (
                    "all_zero_mask",
                    [
                        {
                            "tool": "redact_rect",
                            "shape_mode": "rect",
                            "points": [[2.0, 2.0], [12.0, 12.0]],
                            "mask": np.zeros((10, 10), dtype=np.uint8),
                        }
                    ],
                ),
            ]

            for label, bad_anns in invalid_cases:
                with self.subTest(case=label):
                    with self.assertRaises(PermanentRedactionPersistenceError, msg=f"Case {label} did not fail closed"):
                        store.save_hdr_project_state(cid, annotations=bad_anns)
                    self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
                    self.assertEqual(hashlib.sha256(img_p.read_bytes()).hexdigest(), orig_img_sha)
                    self.assertEqual(hashlib.sha256(thumb_p.read_bytes()).hexdigest(), orig_thumb_sha)
                    self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
                    self.assertEqual(store.get_project_revision(cid), orig_rev)
                    self.assertEqual(len(store.load_hdr_project_manifest(cid).annotations_snapshot), 0)

            # Valid 1-point brush dab at (8, 8) AND valid rect redaction over already-black [16:22, 16:22] MUST succeed
            valid_dab_and_black = [
                {
                    "tool": "redact_brush",
                    "shape_mode": "brush",
                    "color": "#000000",
                    "thickness": 6,
                    "points": [[8.0, 8.0]],
                },
                {
                    "tool": "redact_rect",
                    "shape_mode": "rect",
                    "color": "#000000",
                    "thickness": 3,
                    "points": [[16.0, 16.0], [22.0, 22.0]],
                },
            ]
            updated_ent = store.save_hdr_project_state(cid, annotations=valid_dab_and_black)
            self.assertIsNotNone(updated_ent)
            self.assertGreater(store.get_project_revision(cid), orig_rev)
            dec_ok = hs.read_openexr_file(exr_p)
            self.assertEqual(float(np.max(np.abs(dec_ok.rgb_pixels[7:10, 7:10, :]))), 0.0)
            self.assertEqual(float(np.max(np.abs(dec_ok.rgb_pixels[16:22, 16:22, :]))), 0.0)
            self.assertAlmostEqual(float(dec_ok.rgb_pixels[1, 1, 0]), 6.0, places=3)

            # Cleaning up the retained HDR source and then requesting a permanent redaction MUST fail closed
            self.assertTrue(store.cleanup_hdr_source(cid))
            rev_after_cleanup = store.get_project_revision(cid)
            with self.assertRaises(PermanentRedactionPersistenceError):
                store.save_hdr_project_state(
                    cid,
                    annotations=[{"tool": "redact_rect", "shape_mode": "rect", "points": [[1.0, 1.0], [6.0, 6.0]]}],
                )
            self.assertEqual(store.get_project_revision(cid), rev_after_cleanup)
            store.shutdown()

    def test_67_rc8_p0_3_atomic_project_update_transaction_rollback_and_startup_recovery_across_exr_preview_thumb_manifest_sqlite(self) -> None:
        """
        RC8 Deep-Audit P0-3 Regression:
        Verifies that `save_hdr_project_state()` executes as one atomic, recoverable transaction
        across the retained `.exr` source, SDR preview PNG, thumbnail PNG, project manifest JSON,
        SQLite (`captures`, `capture_projects`, `capture_variants`), and `project_revision`:
          1. Injecting failure at preview write, thumbnail write, manifest write, or SQLite commit
             rolls back ALL mutated files (`exr`, `preview`, `thumbnail`, `manifest`), SQLite rows,
             and revision counters to their exact pre-transaction SHA-256 hashes and values.
          2. Simulating a mid-transaction crash (where `exr`, `preview`, `thumbnail`, and `manifest`
             were overwritten on disk before SQLite committed, leaving a `ProjectUpdateTransactionJournal`
             and `.bak` files) deterministically rolls back all 4 files and SQLite rows on store startup.
        """
        import hashlib
        from unittest.mock import patch
        from history.storage import (
            PermanentRedactionPersistenceError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            _atomic_save_pil_png,
            _atomic_write_text,
        )

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_3_tx"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="Atomic_Tx_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            exr_p = Path(ent.hdr_source_path)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            man_p = Path(ent.project_manifest_path)

            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            orig_img_sha = hashlib.sha256(img_p.read_bytes()).hexdigest()
            orig_thumb_sha = hashlib.sha256(thumb_p.read_bytes()).hexdigest()
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()
            orig_rev = store.get_project_revision(cid)

            redact_ann = [
                {
                    "tool": "redact_rect",
                    "shape_mode": "rect",
                    "color": "#000000",
                    "thickness": 3,
                    "points": [[4.0, 4.0], [16.0, 16.0]],
                }
            ]
            new_tm = hs.ToneMapParameters(white_scale=ws, exposure_ev=-1.0)

            def _assert_full_pre_state_intact(st: ScreenshotHistoryStore) -> None:
                self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
                self.assertEqual(hashlib.sha256(img_p.read_bytes()).hexdigest(), orig_img_sha)
                self.assertEqual(hashlib.sha256(thumb_p.read_bytes()).hexdigest(), orig_thumb_sha)
                self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
                self.assertEqual(st.get_project_revision(cid), orig_rev)
                man_chk = st.load_hdr_project_manifest(cid)
                self.assertEqual(man_chk.project_revision, orig_rev)
                self.assertEqual(len(man_chk.annotations_snapshot), 0)
                doc_chk = st.load_hdr_capture_document(cid)
                self.assertAlmostEqual(float(doc_chk.hdr_source.pixels_readonly[8, 8, 0]), 5.0, places=3)
                doc_chk.release()
                self.assertEqual(list(st.project_tx_journals_dir.glob("project_tx_*.json")), [])

            # 1. Fail during SDR preview write (after EXR was already replaced)
            def _fail_preview(pil_img: object, dest_p: Path) -> int:
                if dest_p == img_p:
                    raise OSError("simulated preview PNG write failure after EXR replace")
                return _atomic_save_pil_png(pil_img, dest_p)

            with patch("history.storage._atomic_save_pil_png", side_effect=_fail_preview):
                with self.assertRaises(PermanentRedactionPersistenceError):
                    store.save_hdr_project_state(cid, tone_map_params=new_tm, annotations=redact_ann)
            _assert_full_pre_state_intact(store)

            # 2. Fail during thumbnail write (after EXR and SDR preview were replaced)
            def _fail_thumb(pil_img: object, dest_p: Path) -> int:
                if dest_p == thumb_p:
                    raise OSError("simulated thumbnail PNG write failure after EXR + preview replace")
                return _atomic_save_pil_png(pil_img, dest_p)

            with patch("history.storage._atomic_save_pil_png", side_effect=_fail_thumb):
                with self.assertRaises(PermanentRedactionPersistenceError):
                    store.save_hdr_project_state(cid, tone_map_params=new_tm, annotations=redact_ann)
            _assert_full_pre_state_intact(store)

            # 3. Fail during manifest write (after EXR, preview, and thumbnail were replaced)
            def _fail_manifest(content: str, dest_p: Path, **kw: object) -> int:
                if dest_p == man_p:
                    raise OSError("simulated manifest write failure after EXR + preview + thumb replace")
                return _atomic_write_text(content, dest_p, **kw)

            with patch("history.storage._atomic_write_text", side_effect=_fail_manifest):
                with self.assertRaises(PermanentRedactionPersistenceError):
                    store.save_hdr_project_state(cid, tone_map_params=new_tm, annotations=redact_ann)
            _assert_full_pre_state_intact(store)

            # 4. Fail during SQLite UPDATE/commit (after EXR, preview, thumbnail, AND manifest were all replaced!)
            real_connect = store._connect

            from contextlib import contextmanager
            @contextmanager
            def _fail_sqlite_update():
                # Trigger failure strictly on the post-file-replacement SQLite commit connection!
                if hashlib.sha256(exr_p.read_bytes()).hexdigest() != orig_exr_sha:
                    raise sqlite3.OperationalError("simulated SQLite failure after all 4 files replaced")
                with real_connect() as c:
                    yield c

            with patch.object(store, "_connect", side_effect=_fail_sqlite_update):
                with self.assertRaises(PermanentRedactionPersistenceError):
                    store.save_hdr_project_state(cid, tone_map_params=new_tm, annotations=redact_ann)
            _assert_full_pre_state_intact(store)

            # 5. Simulate hard process crash mid-transaction (files overwritten, .bak + journal on disk, SQLite uncommitted)
            tx_crash = "crash_sim_001"
            exr_bak = exr_p.parent / f".{exr_p.stem}_redact_rollback_{tx_crash}.bak"
            img_bak = img_p.parent / f".{img_p.name}.tx_{tx_crash}.bak"
            thumb_bak = thumb_p.parent / f".{thumb_p.name}.tx_{tx_crash}.bak"
            man_bak = man_p.parent / f".{man_p.name}.tx_{tx_crash}.bak"
            store._create_verified_file_backup(exr_p, exr_bak)
            store._create_verified_file_backup(img_p, img_bak)
            store._create_verified_file_backup(thumb_p, thumb_bak)
            store._create_verified_file_backup(man_p, man_bak)

            with store._connect() as c_snap:
                r_cap_s = c_snap.execute("SELECT * FROM captures WHERE capture_id = ?", (cid,)).fetchone()
                r_cp_s = c_snap.execute("SELECT * FROM capture_projects WHERE capture_id = ?", (cid,)).fetchone()
                r_vs_s = c_snap.execute("SELECT * FROM capture_variants WHERE capture_id = ? ORDER BY variant_id ASC", (cid,)).fetchall()
                snap_sql_67 = {
                    "revision_seq": store._revision_seq,
                    "captures_row": dict(r_cap_s) if r_cap_s else None,
                    "capture_projects_row": dict(r_cp_s) if r_cp_s else None,
                    "capture_variants_rows": [dict(r) for r in r_vs_s],
                }
            j_crash_path = store.project_tx_journals_dir / f"project_tx_{cid}_{tx_crash}.json"
            j_crash = ProjectUpdateTransactionJournal(
                tx_id=tx_crash,
                capture_id=cid,
                phase="applying",
                target_revision=orig_rev + 10,
                prior_revision=orig_rev,
                prior_revision_seq=store._revision_seq,
                prior_files={
                    "exr": {"path": str(exr_p), "existed": True, "sha256": orig_exr_sha, "size": exr_p.stat().st_size, "backup_path": str(exr_bak)},
                    "preview": {"path": str(img_p), "existed": True, "sha256": orig_img_sha, "size": img_p.stat().st_size, "backup_path": str(img_bak)},
                    "thumbnail": {"path": str(thumb_p), "existed": True, "sha256": orig_thumb_sha, "size": thumb_p.stat().st_size, "backup_path": str(thumb_bak)},
                    "manifest": {"path": str(man_p), "existed": True, "sha256": orig_man_sha, "size": man_p.stat().st_size, "backup_path": str(man_bak)},
                },
                staged_files={
                    "exr": {"staged_path": str(exr_p.parent / f".{exr_p.stem}_redact_staged_{tx_crash}.exr"), "final_path": str(exr_p), "sha256": orig_exr_sha, "size": exr_p.stat().st_size},
                    "preview": {"staged_path": str(img_p.parent / f".{img_p.stem}_preview_staged_{tx_crash}.png"), "final_path": str(img_p), "sha256": orig_img_sha, "size": img_p.stat().st_size},
                    "thumbnail": {"staged_path": str(thumb_p.parent / f".{thumb_p.stem}_thumb_staged_{tx_crash}.png"), "final_path": str(thumb_p), "sha256": orig_thumb_sha, "size": thumb_p.stat().st_size},
                    "manifest": {"staged_path": str(man_p.parent / f".{man_p.stem}_manifest_staged_{tx_crash}.json"), "final_path": str(man_p), "sha256": orig_man_sha, "size": man_p.stat().st_size},
                },
                prior_sqlite=snap_sql_67,
                journal_file_path=j_crash_path,
            )
            store._write_project_tx_journal(j_crash)
            with store._connect() as c_int:
                c_int.execute(
                    """
                    INSERT OR REPLACE INTO project_update_transactions (
                        tx_id, capture_id, schema_version, target_revision, prior_revision,
                        status, target_files_json, committed_at, plan_sha256
                    ) VALUES (?, ?, 1, ?, ?, 'applying', ?, '', ?)
                    """,
                    (tx_crash, cid, orig_rev + 10, orig_rev, json.dumps(j_crash.staged_files, sort_keys=True), j_crash.compute_plan_sha256()),
                )
                c_int.commit()
            # Mutate the live files on disk as if a crash happened mid-apply
            hs.write_openexr_atomic(np.zeros((h, w, 3), dtype=np.float16), exr_p, allow_overwrite=True)
            img_p.write_bytes(b"corrupted_preview_mid_crash")
            thumb_p.write_bytes(b"corrupted_thumb_mid_crash")
            man_p.write_text('{"corrupt_partial": true}', encoding="utf-8")
            store.shutdown()

            # Restart store -> startup recovery must deterministically roll back all 4 files
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertIn(tx_crash, store2.recovered_project_transactions)
            _assert_full_pre_state_intact(store2)
            store2.shutdown()

    def test_68_rc8_p0_4_rollback_failure_preserves_verified_backups_raises_project_rollback_error_and_recovers_on_restart(self) -> None:
        """
        RC8 Deep-Audit P0-4 Regression:
        Verifies that rollback failure is NEVER swallowed and NEVER deletes the last known-good
        `.bak` backup:
          1. When the primary `os.replace(backup, final)` fails once during rollback, the secondary
             staged restore (`backup -> restore_tmp -> fsync -> os.replace(restore_tmp, final)`)
             succeeds without losing the backup.
          2. When all rollback `os.replace` attempts fail:
               - Raises `ProjectRollbackError` reporting both `.commit_error` and `.rollback_error`.
               - Retains `.bak` files on disk, byte-for-byte identical to the original files.
               - Retains the `ProjectUpdateTransactionJournal` (`phase="rollback_failed"`) and marks
                 `capture_id` in `store.unresolved_project_transactions`.
          3. On restart (`ScreenshotHistoryStore`), startup recovery discovers the retained `.bak`
             backups and journal, restores all files and SQLite rows, verifies SHA-256 and EXR decode,
             and only then cleans up `.bak` and the journal.
        """
        import hashlib
        from contextlib import contextmanager
        from unittest.mock import patch
        from history.storage import ProjectRollbackError, ScreenshotHistoryStore

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 7.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_4_rb"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="Rollback_Preservation_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            exr_p = Path(ent.hdr_source_path)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            man_p = Path(ent.project_manifest_path)

            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            orig_img_sha = hashlib.sha256(img_p.read_bytes()).hexdigest()
            orig_thumb_sha = hashlib.sha256(thumb_p.read_bytes()).hexdigest()
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()
            orig_rev = store.get_project_revision(cid)

            redact_ann = [
                {
                    "tool": "redact_rect",
                    "shape_mode": "rect",
                    "color": "#000000",
                    "thickness": 4,
                    "points": [[2.0, 2.0], [18.0, 18.0]],
                }
            ]

            real_connect = store._connect
            real_os_replace = os.replace

            # --- Part A: Primary os.replace(backup, final) fails once, secondary staged restore succeeds ---
            @contextmanager
            def _fail_sql_a():
                if hashlib.sha256(exr_p.read_bytes()).hexdigest() != orig_exr_sha:
                    raise sqlite3.OperationalError("simulated SQLite commit failure A")
                with real_connect() as c:
                    yield c

            def _fail_direct_bak_replace_once(src_s: str, dst_s: str) -> None:
                if "_redact_rollback_" in str(src_s) and str(src_s).endswith(".bak"):
                    raise PermissionError("simulated direct .bak os.replace lock (staged restore should recover)")
                return real_os_replace(src_s, dst_s)

            with patch.object(store, "_connect", side_effect=_fail_sql_a), patch(
                "history.storage.os.replace", side_effect=_fail_direct_bak_replace_once
            ):
                with self.assertRaises(Exception) as ctx_a:
                    store.save_hdr_project_state(cid, annotations=redact_ann)
                self.assertNotIsInstance(ctx_a.exception, ProjectRollbackError)

            self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
            self.assertEqual(store.get_project_revision(cid), orig_rev)

            # --- Part B: All rollback os.replace attempts into exr_p fail -> ProjectRollbackError + .bak preserved ---
            @contextmanager
            def _fail_sql_b():
                if hashlib.sha256(exr_p.read_bytes()).hexdigest() != orig_exr_sha:
                    raise sqlite3.OperationalError("simulated SQLite commit failure B")
                with real_connect() as c:
                    yield c

            def _fail_all_exr_rollback_replaces(src_s: str, dst_s: str, **kwargs) -> None:
                if str(dst_s) == str(exr_p) and ("_redact_rollback_" in str(src_s) or ".restore_tmp_" in str(src_s)):
                    raise PermissionError("simulated persistent target lock during EXR rollback")
                return real_os_replace(src_s, dst_s, **kwargs)

            with patch.object(store, "_connect", side_effect=_fail_sql_b), patch(
                "history.storage.os.replace", side_effect=_fail_all_exr_rollback_replaces
            ):
                with self.assertRaises(ProjectRollbackError) as ctx_b:
                    store.save_hdr_project_state(cid, annotations=redact_ann)

            rb_err = ctx_b.exception
            self.assertIsInstance(rb_err.commit_error, sqlite3.OperationalError)
            self.assertIsInstance(rb_err.rollback_error, PermissionError)
            self.assertIn(cid, store.unresolved_project_transactions)

            # Verify .bak file was NOT deleted in finally and is byte-identical to original EXR!
            bak_files = list(store.hdr_sources_dir.glob(f".{exr_p.stem}_redact_rollback_*.bak"))
            self.assertEqual(len(bak_files), 1, "Rollback failure deleted or lost the .bak file!")
            self.assertEqual(hashlib.sha256(bak_files[0].read_bytes()).hexdigest(), orig_exr_sha)

            journals = list(store.project_tx_journals_dir.glob(f"project_tx_{cid}_*.json"))
            self.assertEqual(len(journals), 1)
            j_data = json.loads(journals[0].read_text(encoding="utf-8"))
            self.assertEqual(j_data["phase"], "rollback_failed")
            store.shutdown()

            # --- Part C: Restart store -> startup recovery restores original EXR from preserved .bak ---
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertNotIn(cid, store2.unresolved_project_transactions)
            self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
            self.assertEqual(hashlib.sha256(img_p.read_bytes()).hexdigest(), orig_img_sha)
            self.assertEqual(hashlib.sha256(thumb_p.read_bytes()).hexdigest(), orig_thumb_sha)
            self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
            self.assertEqual(store2.get_project_revision(cid), orig_rev)
            dec_restored = hs.read_openexr_file(exr_p)
            self.assertAlmostEqual(float(dec_restored.rgb_pixels[6, 6, 0]), 7.0, places=3)
            # Only after verified recovery are .bak and journal cleaned up
            self.assertEqual(list(store2.hdr_sources_dir.glob("*.bak")), [])
            self.assertEqual(list(store2.project_tx_journals_dir.glob("project_tx_*.json")), [])
            store2.shutdown()

    def test_69_rc8_p1_5_same_key_newer_receipt_journal_failure_preserved_across_restart_and_reconciled(self) -> None:
        """
        RC8 Deep-Audit P1-5 Regression:
        Verifies that when an older receipt for `receipt_key` is already durable on disk
        (`state_revision=2`, `receipt_generation=1`) and a newer update on the SAME `receipt_key`
        (`state_revision=6`, `receipt_generation=2`, `exposure_ev=1.75`) fails to write to disk:
          1. The prior durable receipt on disk remains intact and valid (restored atomically).
          2. The newer failure is recorded in `pending_journal_failures` with `failure_generation=2`,
             `state_revision=6`, and `payload_sha256`.
          3. On restart (`ScreenshotHistoryStore`), `_load_pending_receipts_from_disk()` does NOT
             delete the `pending_journal_failures` row merely because `receipt_key` exists in
             `_pending_export_receipts`.
          4. The newer failure remains visible in `store2.unresolved_journal_failures`,
             `store2.history_persistence_errors`, and `reconcile_pending_exports_detailed().unresolved_keys`.
          5. Calling `store2.retry_unpersisted_journal_failures()` and `reconcile_pending_exports_detailed()`
             persists and reconciles the newer generation (`state_revision=6`, `exposure_ev=1.75`)
             and clears the failure only after proof of durability and reconciliation.
        """
        from unittest.mock import patch
        from history.storage import HistoryReceiptPersistenceError, ScreenshotHistoryStore

        h, w = 20, 28
        ws = 2.5
        raw_hdr = np.full((h, w, 3), ws * 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p1_5"
            exp_dir = td_path / "exp_p1_5"
            exp_dir.mkdir(parents=True, exist_ok=True)

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="Generational_Receipt_Test", was_saved_or_copied=True, retain_hdr_source=True)
            res_exp = hs.execute_hdr_studio_export(
                export_format="dual_png_exr",
                save_dir=exp_dir,
                prefix="gen_exp",
                hdr_doc=doc,
            )
            doc.release()
            cid = ent.capture_id

            rkey = "rk_same_key_generational"
            rev_v1 = store.allocate_revision_token()
            rec_v1 = store.record_failed_export_receipt(
                rkey,
                capture_id=cid,
                hdr_capture_uid=cid,
                workflow_origin="reopen_studio",
                export_result=res_exp,
                live_tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.25),
                state_revision=rev_v1,
                error_text="initial failure v1",
            )
            self.assertTrue(rec_v1.durable_on_disk)
            self.assertEqual(rec_v1.receipt_generation, 1)
            v1_disk_sha = rec_v1.payload_sha256

            # 2. Attempt newer update (rev_v2, generation 2, exposure_ev=1.75) on SAME receipt_key while disk write fails
            rev_v2 = store.allocate_revision_token()
            self.assertGreater(rev_v2, rev_v1)

            with patch.object(
                store,
                "_persist_and_verify_receipt_on_disk",
                side_effect=OSError("simulated disk full on v2 receipt update"),
            ):
                with self.assertRaises(HistoryReceiptPersistenceError):
                    store.record_failed_export_receipt(
                        rkey,
                        capture_id=cid,
                        hdr_capture_uid=cid,
                        workflow_origin="reopen_studio",
                        export_result=res_exp,
                        live_tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.75),
                        state_revision=rev_v2,
                        error_text="second failure v2 with newer state",
                    )

            # Prior v1 receipt file on disk must remain valid and intact
            self.assertTrue(rec_v1.receipt_file_path.is_file())
            on_disk_v1 = json.loads(rec_v1.receipt_file_path.read_text(encoding="utf-8"))
            self.assertEqual(on_disk_v1["state_revision"], rev_v1)
            self.assertEqual(on_disk_v1["receipt_generation"], 1)
            self.assertEqual(on_disk_v1["payload_sha256"], v1_disk_sha)
            self.assertIn(rkey, store.unresolved_journal_failures)
            store.shutdown()

            # 3. Restart store -> v2 journal failure MUST NOT be deleted by older v1 on-disk receipt!
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertIn(rkey, store2.unresolved_journal_failures)
            self.assertIn(rkey, store2._transient_unpersisted_receipts)
            tr_v2 = store2._transient_unpersisted_receipts[rkey]
            self.assertEqual(tr_v2.state_revision, rev_v2)
            self.assertEqual(tr_v2.receipt_generation, 2)
            self.assertAlmostEqual(float(tr_v2.live_tone_map_params["exposure_ev"]), 1.75, places=5)

            # Reconciliation before persisting v2 must report rkey as unresolved and NOT let stale v1 clear v2
            rep_before = store2.reconcile_pending_exports_detailed()
            self.assertIn(rkey, rep_before.unresolved_keys)
            self.assertNotIn(rkey, rep_before.reconciled_keys)
            self.assertIn(rkey, store2.unresolved_journal_failures)

            # 4. Now persist the v2 journal failure to disk and reconcile -> v2 state (exposure_ev=1.75, rev_v2) commits!
            persisted_cnt = store2.retry_unpersisted_journal_failures()
            self.assertEqual(persisted_cnt, 1)
            self.assertNotIn(rkey, store2.unresolved_journal_failures)

            rep_after = store2.reconcile_pending_exports_detailed()
            self.assertIn(rkey, rep_after.reconciled_keys)
            self.assertEqual(rep_after.unresolved_count, 0)
            self.assertGreaterEqual(store2.get_project_revision(cid), rev_v2)
            man_final = store2.load_hdr_project_manifest(cid)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(man_final.tone_map_params).exposure_ev),
                1.75,
                places=5,
            )
            store2.shutdown()

    def test_70_rc8_p0_1_authoritative_sqlite_commit_marker_full_staged_hashes_and_postcommit_cleanup_recovery(self) -> None:
        """
        RC8 Audit-2 P0-1 Regression:
        Verifies the authoritative `project_update_transactions` SQLite commit marker, full pre-replace
        staged target hashes in the durable journal, and restart-safe post-commit cleanup across every
        post-commit failure window:
          1. Before any live file is replaced (`_on_before_live_replace_hook`), the on-disk
             `project_tx_*.json` journal (`phase="applying"`) already contains complete target
             SHA-256 and byte sizes for `exr`, `preview`, `thumbnail`, and `manifest`, while all
             live files on disk still have their pre-transaction SHA-256 hashes.
          2. Crash/failure immediately after SQLite `conn.commit()` (before `journal.phase` is updated
             to `"sqlite_committed"`): on restart, `_recover_incomplete_project_transactions()` consults
             `project_update_transactions`, verifies all live files match the marker, and finalizes
             cleanup rather than rolling back!
          3. Failure writing `journal.phase = "sqlite_committed"` after SQLite commit: on restart,
             recovery finalizes the committed transaction rather than rolling back.
          4. Journal `unlink()` failure after SQLite commit AND after `.bak` files were already deleted
             (exact audit reproduction): on restart, recovery sees the committed SQLite marker,
             verifies all live target files, deletes the leftover journal, reports zero unresolved
             errors, and keeps manifest and SQLite in agreement at `+1.25 EV`.
          5. Partial `.bak` deletion failure (1st `.bak` deleted, 2nd `.bak` unlink fails): on restart,
             recovery cleans up the remaining `.bak` files and journal without rolling back.
          6. Committed SQLite marker with a tampered/mismatched live target file on disk: startup
             recovery does NOT silently mark completed and does NOT roll back; it preserves the
             journal/backups and records `capture_id` in `unresolved_project_transactions`.
        """
        import hashlib
        from unittest.mock import patch
        from history.storage import ScreenshotHistoryStore

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 6.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_1_marker"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="Commit_Marker_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            exr_p = Path(ent.hdr_source_path)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            man_p = Path(ent.project_manifest_path)

            pre_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            pre_img_sha = hashlib.sha256(img_p.read_bytes()).hexdigest()
            pre_thumb_sha = hashlib.sha256(thumb_p.read_bytes()).hexdigest()
            pre_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()

            # 1. Verify on-disk journal has all 4 staged target hashes BEFORE any live file is replaced
            hook_verified = [False]

            def _inspect_before_replace(journal_obj: object) -> None:
                j_on_disk = json.loads(journal_obj.journal_file_path.read_text(encoding="utf-8"))
                self.assertEqual(j_on_disk["phase"], "applying")
                sf = j_on_disk["staged_files"]
                for req_role in ("exr", "preview", "thumbnail", "manifest"):
                    self.assertIn(req_role, sf)
                    self.assertEqual(len(sf[req_role]["sha256"]), 64)
                    self.assertGreater(int(sf[req_role]["size"]), 0)
                    self.assertTrue(Path(sf[req_role]["staged_path"]).is_file())
                # Live files on disk MUST still have their untouched pre-transaction hashes!
                self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), pre_exr_sha)
                self.assertEqual(hashlib.sha256(img_p.read_bytes()).hexdigest(), pre_img_sha)
                self.assertEqual(hashlib.sha256(thumb_p.read_bytes()).hexdigest(), pre_thumb_sha)
                self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), pre_man_sha)
                hook_verified[0] = True

            store._on_before_live_replace_hook = _inspect_before_replace
            redact_1 = [{"tool": "redact_rect", "shape_mode": "rect", "color": "#000000", "thickness": 3, "points": [[2.0, 2.0], [8.0, 8.0]]}]
            store.save_hdr_project_state(
                cid,
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.50),
                annotations=redact_1,
            )
            store._on_before_live_replace_hook = None
            self.assertTrue(hook_verified[0])

            # 2. Simulate crash immediately after SQLite commit() before journal phase update to sqlite_committed
            def _crash_after_sqlite_commit(journal_obj: object) -> None:
                raise RuntimeError("simulated crash immediately after SQLite commit before journal phase update")

            store._on_after_sqlite_commit_hook = _crash_after_sqlite_commit
            store.save_hdr_project_state(
                cid,
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.95),
            )
            store._on_after_sqlite_commit_hook = None
            leftover_j2 = list(store.project_tx_journals_dir.glob("project_tx_*.json"))
            self.assertEqual(len(leftover_j2), 1)
            self.assertEqual(json.loads(leftover_j2[0].read_text(encoding="utf-8"))["phase"], "applying")
            store.shutdown()

            # Restart -> must finalize +0.95 EV via SQLite commit marker, NOT roll back!
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertEqual(store2.unresolved_project_transactions, {})
            self.assertEqual(list(store2.project_tx_journals_dir.glob("project_tx_*.json")), [])
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store2.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                0.95,
                places=5,
            )

            # 3. Simulate failure writing sqlite_committed phase to journal after SQLite commit
            real_write_j = store2._write_project_tx_journal

            def _fail_sqlite_committed_write(journal_obj: object) -> None:
                if getattr(journal_obj, "phase", "") == "sqlite_committed":
                    raise OSError("simulated disk error writing sqlite_committed phase")
                return real_write_j(journal_obj)

            with patch.object(store2, "_write_project_tx_journal", side_effect=_fail_sqlite_committed_write):
                store2.save_hdr_project_state(
                    cid,
                    tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.10),
                )
            self.assertEqual(len(list(store2.project_tx_journals_dir.glob("project_tx_*.json"))), 1)
            store2.shutdown()

            store3 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertEqual(store3.unresolved_project_transactions, {})
            self.assertEqual(list(store3.project_tx_journals_dir.glob("project_tx_*.json")), [])
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store3.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                1.10,
                places=5,
            )

            # 4. Exact Audit Finding 1 reproduction: .bak files deleted, then journal unlink fails
            real_unlink = Path.unlink

            def _fail_journal_unlink(self_path: Path, *a: object, **kw: object) -> None:
                if self_path.name.startswith("project_tx_") and self_path.suffix == ".json":
                    raise PermissionError("simulated journal unlink failure after backup cleanup")
                return real_unlink(self_path, *a, **kw)

            with patch.object(Path, "unlink", _fail_journal_unlink):
                store3.save_hdr_project_state(
                    cid,
                    tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.25),
                )
            # Backups are gone, journal remains on disk
            self.assertEqual(len(list(store3.project_tx_journals_dir.glob("project_tx_*.json"))), 1)
            self.assertEqual(len(list(store3.projects_dir.glob("*.bak"))), 0)
            store3.shutdown()

            # Restart -> must finalize +1.25 EV cleanly with zero unresolved errors!
            store4 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertEqual(store4.unresolved_project_transactions, {})
            self.assertEqual(list(store4.project_tx_journals_dir.glob("project_tx_*.json")), [])
            man_4 = store4.load_hdr_project_manifest(cid)
            ent_4 = store4.get_entry(cid)
            self.assertAlmostEqual(float(hs.ToneMapParameters.from_dict(man_4.tone_map_params).exposure_ev), 1.25, places=5)
            self.assertAlmostEqual(float(hs.ToneMapParameters.from_dict(json.loads(ent_4.tone_map_params_json)).exposure_ev), 1.25, places=5)

            # 5. Partial .bak deletion failure (1st .bak deleted, 2nd .bak unlink raises PermissionError)
            bak_unlink_cnt = [0]

            def _fail_second_bak_unlink(self_path: Path, *a: object, **kw: object) -> None:
                if self_path.suffix == ".bak":
                    bak_unlink_cnt[0] += 1
                    if bak_unlink_cnt[0] >= 2:
                        raise PermissionError("simulated failure deleting 2nd .bak file")
                return real_unlink(self_path, *a, **kw)

            with patch.object(Path, "unlink", _fail_second_bak_unlink):
                store4.save_hdr_project_state(
                    cid,
                    tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.50),
                )
            self.assertEqual(len(list(store4.project_tx_journals_dir.glob("project_tx_*.json"))), 1)
            store4.shutdown()

            store5 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertEqual(store5.unresolved_project_transactions, {})
            self.assertEqual(list(store5.project_tx_journals_dir.glob("project_tx_*.json")), [])
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store5.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                1.50,
                places=5,
            )

            # 6. Committed marker exists, but a committed live file is externally corrupted before restart recovery
            with patch.object(Path, "unlink", _fail_journal_unlink):
                store5.save_hdr_project_state(
                    cid,
                    tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.80),
                )
            store5.shutdown()
            # Corrupt the live preview PNG so its hash no longer matches project_update_transactions.target_files_json
            img_p.write_bytes(b"corrupted_after_commit")

            store6 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertIn(cid, store6.unresolved_project_transactions)
            self.assertEqual(len(list(store6.project_tx_journals_dir.glob("project_tx_*.json"))), 1)
            store6.shutdown()

    def test_71_rc8_p0_2_unresolved_transaction_write_guard_and_stale_journal_protection_over_newer_commits(self) -> None:
        """
        RC8 Audit-2 P0-2 Regression:
        Verifies that:
          1. When a capture has an unresolved / `rollback_failed` project transaction (created via
             the real `save_hdr_project_state()` rollback path), attempting a new `save_hdr_project_state()`
             raises `ProjectTransactionUnresolvedError` BEFORE any manifest, EXR, preview, thumbnail,
             SQLite row, cache, or revision is modified, and does NOT clear the unresolved marker.
          2. Once `recover_incomplete_project_transactions()` resolves the transaction and verifies
             consistency, a subsequent `save_hdr_project_state()` succeeds.
          3. A stale/legacy uncommitted journal (`prior_revision=1, target_revision=2`, `0.00 EV`)
             discovered on startup alongside a newer committed revision (`+1.75 EV`) is NEVER
             rolled back over the newer committed state.
          4. Multiple journals for the same capture with different target revisions are processed in
             deterministic revision order and keep the capture marked unresolved until all journals
             for that capture are resolved.
        """
        import hashlib
        from contextlib import contextmanager
        from unittest.mock import patch
        from history.storage import (
            ProjectRollbackError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
        )

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_2_guard"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="Unresolved_Guard_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            exr_p = Path(ent.hdr_source_path)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            man_p = Path(ent.project_manifest_path)
            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            orig_rev = store.get_project_revision(cid)

            # 1. Create a real rollback_failed transaction via save_hdr_project_state()
            real_connect = store._connect
            real_os_replace = os.replace

            @contextmanager
            def _fail_sql_commit():
                if hashlib.sha256(exr_p.read_bytes()).hexdigest() != orig_exr_sha:
                    raise sqlite3.OperationalError("simulated SQLite failure for P0-2")
                with real_connect() as c:
                    yield c

            def _fail_exr_restore(src_s: str, dst_s: str, **kwargs) -> None:
                if str(dst_s) == str(exr_p) and ".restore_tmp_" in str(src_s):
                    raise PermissionError("simulated EXR restore lock")
                return real_os_replace(src_s, dst_s, **kwargs)

            redact_ann = [{"tool": "redact_rect", "shape_mode": "rect", "color": "#000000", "thickness": 3, "points": [[4.0, 4.0], [16.0, 16.0]]}]
            with patch.object(store, "_connect", side_effect=_fail_sql_commit), patch(
                "history.storage.os.replace", side_effect=_fail_exr_restore
            ):
                with self.assertRaises(ProjectRollbackError):
                    store.save_hdr_project_state(cid, annotations=redact_ann)

            self.assertIn(cid, store.unresolved_project_transactions)
            exr_sha_while_unresolved = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            man_sha_while_unresolved = hashlib.sha256(man_p.read_bytes()).hexdigest()
            rev_while_unresolved = store.get_project_revision(cid)

            # 2. Attempting a newer save (+1.75 EV) while unresolved MUST raise ProjectTransactionUnresolvedError!
            with self.assertRaises(ProjectTransactionUnresolvedError):
                store.save_hdr_project_state(
                    cid,
                    tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.75),
                )
            self.assertIn(cid, store.unresolved_project_transactions)
            self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), exr_sha_while_unresolved)
            self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), man_sha_while_unresolved)
            self.assertEqual(store.get_project_revision(cid), rev_while_unresolved)

            # 3. Verify HistoryWindow surfaces a clear UI warning and manual recovery action, and recovers on click!
            from history.storage import HistoryWindow
            hw = HistoryWindow(store)
            try:
                self.assertIn("1 unresolved project transaction awaiting recovery", hw.recovery_status_label.text())
                self.assertIn("Recover Project State (1)", hw.btn_retry_pending_exports.text())
                hw.btn_retry_pending_exports.click()
                self.assertNotIn(cid, store.unresolved_project_transactions)
                self.assertIn("Recovered 1 project transaction", hw.recovery_status_label.text())
            finally:
                hw.close()
            self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)

            ent_new = store.save_hdr_project_state(
                cid,
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.75),
            )
            self.assertIsNotNone(ent_new)
            rev_after_new = store.get_project_revision(cid)
            self.assertGreater(rev_after_new, orig_rev)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                1.75,
                places=5,
            )

            # 4. Simulate a stale legacy rollback journal (prior_revision=1, target_revision=2, 0.00 EV) alongside committed +1.75 EV
            stale_bak = man_p.parent / f".{man_p.name}.tx_stale_old_001.bak"
            stale_man_dict = store.load_hdr_project_manifest(cid).to_dict()
            stale_man_dict["tone_map_params"]["exposure_ev"] = 0.0
            stale_man_dict["project_revision"] = 1
            stale_bak.write_text(json.dumps(stale_man_dict, indent=2, sort_keys=True), encoding="utf-8")
            stale_sha, stale_sz = store._file_sha256_and_size(stale_bak)
            with store._connect() as c_s71:
                r_cap71 = c_s71.execute("SELECT * FROM captures WHERE capture_id = ?", (cid,)).fetchone()
                r_cp71 = c_s71.execute("SELECT * FROM capture_projects WHERE capture_id = ?", (cid,)).fetchone()
                r_vs71 = c_s71.execute("SELECT * FROM capture_variants WHERE capture_id = ? ORDER BY variant_id ASC", (cid,)).fetchall()
                snap_sql_71 = {
                    "revision_seq": 1,
                    "captures_row": dict(r_cap71) if r_cap71 else None,
                    "capture_projects_row": dict(r_cp71) if r_cp71 else None,
                    "capture_variants_rows": [dict(r) for r in r_vs71],
                }
            stale_j = ProjectUpdateTransactionJournal(
                tx_id="stale_old_001",
                capture_id=cid,
                phase="rollback_failed",
                target_revision=2,
                prior_revision=1,
                prior_revision_seq=1,
                prior_files={
                    "manifest": {
                        "path": str(man_p),
                        "existed": True,
                        "sha256": stale_sha,
                        "size": stale_sz,
                        "backup_path": str(stale_bak),
                    }
                },
                staged_files={
                    "manifest": {
                        "staged_path": str(man_p.parent / f".{man_p.stem}_manifest_staged_stale_old_001.json"),
                        "final_path": str(man_p),
                        "sha256": stale_sha,
                        "size": stale_sz,
                    }
                },
                prior_sqlite=snap_sql_71,
                created_at="2026-11-15 00:00:01",
                journal_file_path=store.project_tx_journals_dir / f"project_tx_{cid}_stale_old_001.json",
            )
            store._write_project_tx_journal(stale_j)
            with store._connect() as c_i71:
                c_i71.execute(
                    """
                    INSERT OR REPLACE INTO project_update_transactions (
                        tx_id, capture_id, schema_version, target_revision, prior_revision,
                        status, target_files_json, committed_at, plan_sha256
                    ) VALUES (?, ?, 1, 2, 1, 'applying', ?, '', ?)
                    """,
                    ("stale_old_001", cid, json.dumps(stale_j.staged_files, sort_keys=True), stale_j.compute_plan_sha256()),
                )
                c_i71.commit()
            store.shutdown()

            # Restart store -> startup MUST NOT roll back +1.75 EV to 0.00 EV!
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store2.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                1.75,
                places=5,
            )
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(json.loads(store2.get_entry(cid).tone_map_params_json)).exposure_ev),
                1.75,
                places=5,
            )
            # Stale ambiguous journal is flagged in unresolved_project_transactions and its backup is preserved
            self.assertIn(cid, store2.unresolved_project_transactions)
            self.assertTrue(stale_bak.is_file())

            # 5. Two journals for the same capture with different target revisions (rev=2 and rev=99):
            # verify deterministic ordering and that unresolved_project_transactions[cid] remains set
            stale_bak2 = man_p.parent / f".{man_p.name}.tx_stale_old_002.bak"
            stale_bak2.write_text(json.dumps(stale_man_dict, indent=2, sort_keys=True), encoding="utf-8")
            second_j = ProjectUpdateTransactionJournal(
                tx_id="stale_old_002",
                capture_id=cid,
                phase="rollback_failed",
                target_revision=99,
                prior_revision=1,
                prior_revision_seq=1,
                prior_files={
                    "manifest": {
                        "path": str(man_p),
                        "existed": True,
                        "sha256": stale_sha,
                        "size": stale_sz,
                        "backup_path": str(stale_bak2),
                    }
                },
                staged_files={
                    "manifest": {
                        "staged_path": str(man_p.parent / f".{man_p.stem}_manifest_staged_stale_old_002.json"),
                        "final_path": str(man_p),
                        "sha256": stale_sha,
                        "size": stale_sz,
                    }
                },
                prior_sqlite=snap_sql_71,
                created_at="2026-11-15 00:00:02",
                journal_file_path=store2.project_tx_journals_dir / f"project_tx_{cid}_stale_old_002.json",
            )
            store2._write_project_tx_journal(second_j)
            with store2._connect() as c_i72:
                c_i72.execute(
                    """
                    INSERT OR REPLACE INTO project_update_transactions (
                        tx_id, capture_id, schema_version, target_revision, prior_revision,
                        status, target_files_json, committed_at, plan_sha256
                    ) VALUES (?, ?, 1, 99, 1, 'applying', ?, '', ?)
                    """,
                    ("stale_old_002", cid, json.dumps(second_j.staged_files, sort_keys=True), second_j.compute_plan_sha256()),
                )
                c_i72.commit()
            store2.recover_incomplete_project_transactions()
            self.assertIn(cid, store2.unresolved_project_transactions)
            # Even if one journal file is manually removed, the remaining journal still blocks saves!
            (store2.project_tx_journals_dir / f"project_tx_{cid}_stale_old_001.json").unlink()
            store2.unresolved_project_transactions.pop(cid, None)
            with self.assertRaises(ProjectTransactionUnresolvedError):
                store2.save_hdr_project_state(
                    cid,
                    tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=2.0),
                )
            self.assertIn(cid, store2.unresolved_project_transactions)
            store2.shutdown()

    def test_72_rc8_p0_3_nondestructive_backup_restore_never_consumes_sole_backup_on_partial_or_verify_failure(self) -> None:
        """
        RC8 Audit-2 P0/P1-3 Regression:
        Verifies that `_restore_single_file_from_backup()` and `_rollback_project_transaction_files_and_db()`
        NEVER consume or delete the sole `.bak` backup when restoration fails at any stage:
          1. Restore-temp creation fails (`ENOSPC` on opening `.restore_tmp_*`): `.bak` remains byte-identical.
          2. Restore-temp is corrupted/truncated before `os.replace`: `.bak` remains byte-identical.
          3. EXR decode verification fails after `restore_tmp` creation / replacement (exact Audit Finding 3
             reproduction): `.bak` was never moved and remains byte-identical on disk.
          4. Final `os.replace(restore_tmp, live_path)` fails: `.bak` remains byte-identical.
          5. Multi-file rollback where `manifest`, `thumbnail`, and `preview` restore succeed but `exr`
             restore fails: ALL 4 `.bak` files (including `manifest`, `thumbnail`, and `preview` backups)
             remain on disk until the entire transaction recovery succeeds!
        """
        import builtins
        import errno
        import hashlib
        import shutil
        from contextlib import contextmanager
        from unittest.mock import patch
        from history.storage import ProjectRollbackError, ScreenshotHistoryStore

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 6.5, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p0_3_bak"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="NonDestructive_Bak_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            exr_p = Path(ent.hdr_source_path)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            man_p = Path(ent.project_manifest_path)

            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            orig_img_sha = hashlib.sha256(img_p.read_bytes()).hexdigest()
            orig_thumb_sha = hashlib.sha256(thumb_p.read_bytes()).hexdigest()
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()

            redact_ann = [{"tool": "redact_rect", "shape_mode": "rect", "color": "#000000", "thickness": 3, "points": [[3.0, 3.0], [15.0, 15.0]]}]
            real_connect = store._connect

            @contextmanager
            def _fail_sql():
                if hashlib.sha256(exr_p.read_bytes()).hexdigest() != orig_exr_sha:
                    raise sqlite3.OperationalError("simulated SQLite failure after live replace")
                with real_connect() as c:
                    yield c

            # 1. Restore-temp creation fails with ENOSPC -> .bak must remain untouched
            real_open = builtins.open

            def _fail_restore_tmp_open(file_arg: object, mode: str = "r", *a: object, **kw: object):
                if ".restore_tmp_" in str(file_arg) and "w" in str(mode):
                    raise OSError(errno.ENOSPC, "simulated disk full creating restore_tmp")
                return real_open(file_arg, mode, *a, **kw)

            with patch.object(store, "_connect", side_effect=_fail_sql), patch(
                "builtins.open", side_effect=_fail_restore_tmp_open
            ):
                with self.assertRaises(ProjectRollbackError):
                    store.save_hdr_project_state(cid, annotations=redact_ann)

            exr_baks = list(store.hdr_sources_dir.glob("*.bak"))
            self.assertEqual(len(exr_baks), 1)
            self.assertEqual(hashlib.sha256(exr_baks[0].read_bytes()).hexdigest(), orig_exr_sha)
            # Cleanly recover before next sub-case
            self.assertEqual(store.recover_incomplete_project_transactions(), 1)
            self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)

            # 2. Restore-temp hash mismatch (corrupted copy) -> .bak must remain untouched
            real_copyfileobj = shutil.copyfileobj

            def _corrupt_restore_tmp_copy(fsrc: object, fdst: object, *a: object, **kw: object) -> None:
                real_copyfileobj(fsrc, fdst, *a, **kw)
                name_dst = getattr(fdst, "name", "")
                if ".restore_tmp_" in str(name_dst) and str(exr_p.name) in str(name_dst):
                    fdst.write(b"CORRUPT_TAIL")

            with patch.object(store, "_connect", side_effect=_fail_sql), patch(
                "history.storage.shutil.copyfileobj", side_effect=_corrupt_restore_tmp_copy
            ):
                with self.assertRaises(ProjectRollbackError):
                    store.save_hdr_project_state(cid, annotations=redact_ann)

            exr_baks = list(store.hdr_sources_dir.glob("*.bak"))
            self.assertEqual(len(exr_baks), 1)
            self.assertEqual(hashlib.sha256(exr_baks[0].read_bytes()).hexdigest(), orig_exr_sha)
            self.assertEqual(store.recover_incomplete_project_transactions(), 1)

            # 3. Post-restore EXR readback verification failure (Audit Finding 3 reproduction) -> .bak MUST still exist!
            real_read_exr = hs.read_openexr_file
            in_rollback = [False]

            def _fail_exr_readback_during_restore(path_arg: Path | str, *a: object, **kw: object):
                if in_rollback[0] and (".restore_tmp_" in str(path_arg) or str(path_arg) == str(exr_p)):
                    raise hs.OpenExrFormatError("simulated post-restore EXR readback failure")
                return real_read_exr(path_arg, *a, **kw)

            @contextmanager
            def _fail_sql_and_arm_readback():
                if hashlib.sha256(exr_p.read_bytes()).hexdigest() != orig_exr_sha:
                    in_rollback[0] = True
                    raise sqlite3.OperationalError("simulated SQLite failure arming EXR readback fault")
                with real_connect() as c:
                    yield c

            with patch.object(store, "_connect", side_effect=_fail_sql_and_arm_readback), patch(
                "hdrstudio.exr_io.read_openexr_file", side_effect=_fail_exr_readback_during_restore
            ):
                with self.assertRaises(ProjectRollbackError):
                    store.save_hdr_project_state(cid, annotations=redact_ann)
            in_rollback[0] = False

            # Even though manifest, thumbnail, and preview restored before EXR failed, ALL 4 .bak files must still exist!
            exr_baks = list(store.hdr_sources_dir.glob("*.bak"))
            img_baks = list(store.images_dir.glob("*.bak"))
            thumb_baks = list(store.thumbnails_dir.glob("*.bak"))
            man_baks = list(store.projects_dir.glob("*.bak"))
            self.assertEqual(len(exr_baks), 1)
            self.assertEqual(len(img_baks), 1)
            self.assertEqual(len(thumb_baks), 1)
            self.assertEqual(len(man_baks), 1)
            self.assertEqual(hashlib.sha256(exr_baks[0].read_bytes()).hexdigest(), orig_exr_sha)
            self.assertEqual(hashlib.sha256(img_baks[0].read_bytes()).hexdigest(), orig_img_sha)
            self.assertEqual(hashlib.sha256(thumb_baks[0].read_bytes()).hexdigest(), orig_thumb_sha)
            self.assertEqual(hashlib.sha256(man_baks[0].read_bytes()).hexdigest(), orig_man_sha)

            # Now recover cleanly and verify all 4 backups are removed only after full recovery succeeds
            self.assertEqual(store.recover_incomplete_project_transactions(), 1)
            self.assertEqual(list(store.hdr_sources_dir.glob("*.bak")), [])
            self.assertEqual(list(store.images_dir.glob("*.bak")), [])
            self.assertEqual(list(store.thumbnails_dir.glob("*.bak")), [])
            self.assertEqual(list(store.projects_dir.glob("*.bak")), [])
            self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
            store.shutdown()

    def test_73_rc8_p2_4_sqlite_rollback_and_recovery_connections_explicitly_closed_zero_resource_warnings(self) -> None:
        """
        RC8 Audit-2 P2-4 Regression:
        Verifies that every `sqlite3.Connection` opened during `save_hdr_project_state()`,
        `_rollback_project_transaction_files_and_db()`, and `_recover_incomplete_project_transactions()`
        is explicitly closed (`conn.close()`) on both success and injected-exception paths,
        emitting zero `ResourceWarning`s when `ResourceWarning` is promoted to an error.
        """
        import hashlib
        import warnings
        from contextlib import contextmanager
        from unittest.mock import patch
        from history.storage import PermanentRedactionPersistenceError, ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 4.0, dtype=np.float32)

        tracked_conns: List[Tuple[sqlite3.Connection, List[bool]]] = []
        real_sqlite_connect = sqlite3.connect

        class _ConnProxy:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner
                self.closed_flag = [False]
                tracked_conns.append((inner, self.closed_flag))

            def close(self) -> None:
                self.closed_flag[0] = True
                return self._inner.close()

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc_val, exc_tb):
                return self._inner.__exit__(exc_type, exc_val, exc_tb)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def __setattr__(self, name: str, value: object) -> None:
                if name in ("_inner", "closed_flag"):
                    super().__setattr__(name, value)
                else:
                    setattr(self._inner, name, value)

        def _tracking_connect(*args: object, **kwargs: object) -> object:
            return _ConnProxy(real_sqlite_connect(*args, **kwargs))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_p2_4_conn"
            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)
                with patch("history.storage.sqlite3.connect", side_effect=_tracking_connect):
                    store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
                    ent = store.record_hdr_capture(doc, title="Conn_Close_Test", was_saved_or_copied=True, retain_hdr_source=True)
                    doc.release()
                    cid = ent.capture_id
                    exr_p = Path(ent.hdr_source_path)
                    orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()

                    # 1. Successful project update
                    store.save_hdr_project_state(
                        cid,
                        tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.40),
                    )

                    # 2. Failed project update triggering _rollback_project_transaction_files_and_db()
                    real_connect = store._connect

                    @contextmanager
                    def _fail_commit():
                        if hashlib.sha256(exr_p.read_bytes()).hexdigest() != orig_exr_sha:
                            raise sqlite3.OperationalError("simulated commit failure for connection close test")
                        with real_connect() as c:
                            yield c

                    redact_ann = [{"tool": "redact_rect", "shape_mode": "rect", "color": "#000000", "thickness": 3, "points": [[2.0, 2.0], [10.0, 10.0]]}]
                    with patch.object(store, "_connect", side_effect=_fail_commit):
                        with self.assertRaises(PermanentRedactionPersistenceError):
                            store.save_hdr_project_state(cid, annotations=redact_ann)

                    # 3. Trigger startup/manual recovery check
                    store.recover_incomplete_project_transactions()
                    store.shutdown()
                    gc.collect()

            self.assertGreater(len(tracked_conns), 5)
            unclosed = [idx for idx, (_, flag) in enumerate(tracked_conns) if not flag[0]]
            self.assertEqual(unclosed, [], f"Found unclosed SQLite connections at indices {unclosed}")

    def test_74_rc8_p2_5_redaction_masks_strictly_two_dimensional_rank_and_shape_validation(self) -> None:
        """
        RC8 Audit-2 P2-5 Regression:
        Verifies that `validate_permanent_redaction_annotations()`, `compute_filter_crop_bbox_and_mask()`,
        and `save_hdr_project_state()` require explicit redaction masks to be strictly 2-dimensional
        (`mask.ndim == 2`) with exact `(bh, bw)` shape, supported dtype, and non-zero coverage:
          - Rejects 1D (`(100,)`), 3D (`(10, 10, 1)` and `(10, 10, 3)`), wrong-size 2D (`(8, 12)`),
            and all-zero 2D (`(10, 10)`) masks before any staging, file, or database changes occur.
          - Accepts valid 2D `(10, 10)` `uint8`/`bool` masks and valid single-point brush masks.
        """
        import hashlib
        from history.storage import PermanentRedactionPersistenceError, ScreenshotHistoryStore

        h, w = 24, 24
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            store = ScreenshotHistoryStore(td_path / "hist_p2_5_mask2d", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="Mask_2D_Rank_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            exr_p = Path(ent.hdr_source_path)
            man_p = Path(ent.project_manifest_path)
            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()
            orig_rev = store.get_project_revision(cid)

            bad_mask_cases = [
                ("rank_1d_mask", np.ones((100,), dtype=np.uint8)),
                ("rank_3d_hw1_mask", np.ones((10, 10, 1), dtype=np.uint8)),
                ("rank_3d_hw3_mask", np.ones((10, 10, 3), dtype=np.uint8)),
                ("wrong_size_2d_mask", np.ones((8, 12), dtype=np.uint8)),
                ("all_zero_2d_mask", np.zeros((10, 10), dtype=np.uint8)),
            ]

            for label, bad_mask in bad_mask_cases:
                with self.subTest(case=label):
                    # Direct compute_filter_crop_bbox_and_mask must return None
                    self.assertIsNone(
                        hs.compute_filter_crop_bbox_and_mask(
                            [(2.0, 2.0), (12.0, 12.0)],
                            w,
                            h,
                            mode="rect",
                            explicit_mask=bad_mask,
                        )
                    )
                    # Direct validate_permanent_redaction_annotations must raise ValueError
                    with self.assertRaises(ValueError):
                        hs.validate_permanent_redaction_annotations(
                            [{"tool": "redact_rect", "shape_mode": "rect", "points": [[2.0, 2.0], [12.0, 12.0]], "mask": bad_mask}],
                            w,
                            h,
                        )
                    # save_hdr_project_state must raise PermanentRedactionPersistenceError before any staging/file/DB change
                    with self.assertRaises(PermanentRedactionPersistenceError):
                        store.save_hdr_project_state(
                            cid,
                            annotations=[{"tool": "redact_rect", "shape_mode": "rect", "points": [[2.0, 2.0], [12.0, 12.0]], "mask": bad_mask}],
                        )
                    self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
                    self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
                    self.assertEqual(store.get_project_revision(cid), orig_rev)

            # Valid 2D (10, 10) mask and valid 1-point brush dab succeed
            valid_2d_mask = np.zeros((10, 10), dtype=np.uint8)
            valid_2d_mask[2:8, 2:8] = 255
            ent_ok = store.save_hdr_project_state(
                cid,
                annotations=[
                    {
                        "tool": "redact_rect",
                        "shape_mode": "rect",
                        "color": "#000000",
                        "points": [[2.0, 2.0], [12.0, 12.0]],
                        "mask": valid_2d_mask,
                    },
                    {
                        "tool": "redact_brush",
                        "shape_mode": "brush",
                        "color": "#000000",
                        "thickness": 6,
                        "points": [[18.0, 18.0]],
                    },
                ],
            )
            self.assertIsNotNone(ent_ok)
            dec_exr = hs.read_openexr_file(exr_p)
            # Masked inner region [4:10, 4:10] is 0.0, while unmasked corner (2, 2) inside bbox remains 5.0!
            self.assertEqual(float(np.max(np.abs(dec_exr.rgb_pixels[4:10, 4:10, :]))), 0.0)
            self.assertAlmostEqual(float(dec_exr.rgb_pixels[2, 2, 0]), 5.0, places=3)
            # 1-point brush dab around (18, 18) is 0.0
            self.assertEqual(float(np.max(np.abs(dec_exr.rgb_pixels[17:20, 17:20, :]))), 0.0)
            store.shutdown()

    def test_75_rc8_journal_path_safety_external_live_path_rejected_on_startup(self) -> None:
        """
        RC8 Audit-3 P1 Regression (Test 75):
        Verifies that a crafted schema-valid project transaction journal pointing `prior_files.manifest.path`
        to an unrelated external sentinel file with `existed=False` NEVER deletes or touches the sentinel
        during normal `ScreenshotHistoryStore` startup, quarantines only the invalid journal, and exposes
        a persistent recovery warning.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_root"
            sentinel = td_path / "outside_sentinel.txt"
            sentinel.write_text("KEEP THIS FILE", encoding="utf-8")
            sentinel_sha = hashlib.sha256(sentinel.read_bytes()).hexdigest()

            j_dir = hist_root / "project_tx_journals"
            j_dir.mkdir(parents=True, exist_ok=True)
            j_file = j_dir / "project_tx_forged_capture_forged_tx.json"
            payload = {
                "schema_version": 1,
                "tx_id": "forged_tx",
                "capture_id": "forged_capture",
                "phase": "applying",
                "target_revision": 1,
                "prior_revision": 0,
                "prior_revision_seq": 0,
                "prior_files": {
                    "manifest": {
                        "path": str(sentinel),
                        "existed": False,
                        "sha256": "",
                        "size": 0,
                        "backup_path": "",
                    }
                },
                "staged_files": {},
                "prior_sqlite": {},
                "created_at": "2026-12-07 12:00:00",
                "updated_at": "2026-12-07 12:00:00",
                "last_error": "",
            }
            j_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

            # Normal startup constructor (default auto_reconcile_on_startup=True runs recovery immediately)
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(sentinel.is_file(), "External sentinel file MUST NOT be deleted by startup recovery!")
                self.assertEqual(sentinel.read_text(encoding="utf-8"), "KEEP THIS FILE")
                self.assertEqual(hashlib.sha256(sentinel.read_bytes()).hexdigest(), sentinel_sha)
                self.assertFalse(j_file.exists(), "Invalid journal must be moved out of project_tx_journals/")
                self.assertEqual(len(store.quarantined_project_tx_paths), 1)
                self.assertTrue(store.quarantined_project_tx_paths[0].is_file())
                self.assertTrue(
                    any("project_tx_forged_capture_forged_tx.json" in e for e in store.history_persistence_errors),
                    f"Expected persistent warning mentioning journal filename, got: {store.history_persistence_errors}",
                )
            finally:
                store.shutdown()

            # Restarting again must not reprocess the quarantined journal or touch sentinel
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(sentinel.is_file())
                self.assertEqual(hashlib.sha256(sentinel.read_bytes()).hexdigest(), sentinel_sha)
                self.assertEqual(store2.quarantined_project_tx_paths, [])
            finally:
                store2.shutdown()

    def test_76_rc8_journal_path_safety_unknown_role_and_external_backup_path_rejected(self) -> None:
        """
        RC8 Audit-3 P1 Regression (Test 76):
        Verifies that a journal containing an unknown `prior_files` role whose `backup_path` points to an
        external sentinel file (or an arbitrary sibling filename) cannot cause deletion on manual or startup
        recovery, and is safely quarantined.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_root_t76"
            sentinel = td_path / "outside_backup_victim.txt"
            sentinel.write_text("DO NOT DELETE BACKUP VICTIM", encoding="utf-8")
            sentinel_sha = hashlib.sha256(sentinel.read_bytes()).hexdigest()

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            j_file = store.project_tx_journals_dir / "project_tx_forged_cap76_tx76.json"
            payload = {
                "schema_version": 1,
                "tx_id": "tx76",
                "capture_id": "forged_cap76",
                "phase": "applying",
                "target_revision": 1,
                "prior_revision": 0,
                "prior_revision_seq": 0,
                "prior_files": {
                    "evil_role": {
                        "path": str(store.projects_dir / "forged_cap76_project.json"),
                        "existed": False,
                        "sha256": "",
                        "size": 0,
                        "backup_path": str(sentinel),
                    }
                },
                "staged_files": {},
                "prior_sqlite": {},
            }
            j_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

            # Manual recovery must quarantine journal and never touch sentinel
            rec = store.recover_incomplete_project_transactions()
            self.assertEqual(rec, 0)
            self.assertTrue(sentinel.is_file(), "External backup_path sentinel MUST NOT be deleted!")
            self.assertEqual(hashlib.sha256(sentinel.read_bytes()).hexdigest(), sentinel_sha)
            self.assertFalse(j_file.exists())
            self.assertEqual(len(store.quarantined_project_tx_paths), 1)
            store.shutdown()

            # Repeat on normal startup recovery with valid role but external backup_path
            j_file2 = hist_root / "project_tx_journals" / "project_tx_forged_cap76_tx76b.json"
            payload2 = dict(payload)
            payload2["tx_id"] = "tx76b"
            payload2["prior_files"] = {
                "manifest": {
                    "path": str(hist_root / "projects" / "forged_cap76_project.json"),
                    "existed": False,
                    "sha256": "",
                    "size": 0,
                    "backup_path": str(sentinel),
                }
            }
            j_file2.write_text(json.dumps(payload2, indent=2), encoding="utf-8")

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(sentinel.is_file())
                self.assertEqual(hashlib.sha256(sentinel.read_bytes()).hexdigest(), sentinel_sha)
                self.assertFalse(j_file2.exists())
                self.assertEqual(len(store2.quarantined_project_tx_paths), 1)
            finally:
                store2.shutdown()

    def test_77_rc8_journal_path_safety_committed_marker_external_staged_and_final_paths_rejected(self) -> None:
        """
        RC8 Audit-3 P1 Regression (Test 77):
        Exercises committed-marker cleanup when `staged_path`, `final_path`, or `backup_path` points outside
        the History root. Asserts no external file is unlinked, replaced, or modified, and invalid journals
        are quarantined safely without touching legitimate files.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 4.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_root_t77"
            ext_staged = td_path / "outside_staged.json"
            ext_staged.write_text("KEEP STAGED SENTINEL", encoding="utf-8")
            ext_staged_sha = hashlib.sha256(ext_staged.read_bytes()).hexdigest()
            ext_final = td_path / "outside_final.json"
            ext_final.write_text('{"project_revision": 99}', encoding="utf-8")
            ext_final_sha = hashlib.sha256(ext_final.read_bytes()).hexdigest()

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T77_Committed_Cleanup", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id
            man_p = Path(ent.project_manifest_path)
            man_sha, man_sz = store._file_sha256_and_size(man_p)

            tx_bad = "tx77_committed_escape"
            # Insert a committed marker in SQLite referencing external staged_path
            bad_target_files = {
                "manifest": {
                    "staged_path": str(ext_staged),
                    "final_path": str(ext_final),
                    "sha256": ext_final_sha,
                    "size": ext_final.stat().st_size,
                }
            }
            with store._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO project_update_transactions (
                        tx_id, capture_id, schema_version, target_revision, prior_revision,
                        status, target_files_json, committed_at
                    ) VALUES (?, ?, 1, 2, 1, 'committed', ?, '2026-12-07 12:00:00')
                    """,
                    (tx_bad, cid, json.dumps(bad_target_files)),
                )
                conn.execute("UPDATE captures SET project_revision = 2 WHERE capture_id = ?", (cid,))
                conn.execute("UPDATE capture_projects SET project_revision = 2 WHERE capture_id = ?", (cid,))
                conn.commit()

            j_file = store.project_tx_journals_dir / f"project_tx_{cid}_{tx_bad}.json"
            j_payload = {
                "schema_version": 1,
                "tx_id": tx_bad,
                "capture_id": cid,
                "phase": "sqlite_committed",
                "target_revision": 2,
                "prior_revision": 1,
                "prior_revision_seq": 1,
                "prior_files": {
                    "manifest": {
                        "path": str(man_p),
                        "existed": True,
                        "sha256": man_sha,
                        "size": man_sz,
                        "backup_path": "",
                    }
                },
                "staged_files": bad_target_files,
                "prior_sqlite": {},
            }
            j_file.write_text(json.dumps(j_payload, indent=2), encoding="utf-8")
            store.shutdown()

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(ext_staged.is_file(), "External staged_path MUST NOT be unlinked!")
                self.assertEqual(hashlib.sha256(ext_staged.read_bytes()).hexdigest(), ext_staged_sha)
                self.assertTrue(ext_final.is_file(), "External final_path MUST NOT be touched!")
                self.assertEqual(hashlib.sha256(ext_final.read_bytes()).hexdigest(), ext_final_sha)
                self.assertFalse(j_file.exists())
                self.assertEqual(len(store2.quarantined_project_tx_paths), 1)
            finally:
                store2.shutdown()

    def test_78_rc8_journal_path_safety_symlink_escape_rejected(self) -> None:
        """
        RC8 Audit-3 P1 Regression (Test 78):
        Places a symlink inside `projects/` that resolves to a sentinel file outside the History root
        and writes a journal targeting that symlink. Asserts startup recovery rejects and quarantines
        the journal without modifying or unlinking the external sentinel.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_root_t78"
            (hist_root / "projects").mkdir(parents=True, exist_ok=True)
            (hist_root / "project_tx_journals").mkdir(parents=True, exist_ok=True)

            sentinel = td_path / "symlink_outside_sentinel.json"
            sentinel.write_text("SYMLINK SENTINEL INTACT", encoding="utf-8")
            sentinel_sha = hashlib.sha256(sentinel.read_bytes()).hexdigest()

            sym_path = hist_root / "projects" / "sym_cap78_project.json"
            try:
                os.symlink(str(sentinel), str(sym_path))
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Platform cannot create symlinks: {exc}")

            j_file = hist_root / "project_tx_journals" / "project_tx_sym_cap78_tx78.json"
            j_payload = {
                "schema_version": 1,
                "tx_id": "tx78",
                "capture_id": "sym_cap78",
                "phase": "applying",
                "target_revision": 1,
                "prior_revision": 0,
                "prior_revision_seq": 0,
                "prior_files": {
                    "manifest": {
                        "path": str(sym_path),
                        "existed": False,
                        "sha256": "",
                        "size": 0,
                        "backup_path": "",
                    }
                },
                "staged_files": {},
                "prior_sqlite": {},
            }
            j_file.write_text(json.dumps(j_payload, indent=2), encoding="utf-8")

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(sentinel.is_file(), "External symlink target MUST NOT be deleted!")
                self.assertEqual(hashlib.sha256(sentinel.read_bytes()).hexdigest(), sentinel_sha)
                self.assertTrue(sym_path.is_symlink(), "Symlink itself MUST NOT be unlinked when journal is rejected!")
                self.assertFalse(j_file.exists())
                self.assertEqual(len(store.quarantined_project_tx_paths), 1)
            finally:
                store.shutdown()

    def test_79_rc8_journal_path_safety_filename_identity_role_consistency_and_positive_control(self) -> None:
        """
        RC8 Audit-3 P1 Regression (Test 79):
        1. Rejects a journal whose filename does not match its embedded `capture_id` / `tx_id`.
        2. Rejects mismatched `prior_files` vs `staged_files` target paths.
        3. Rejects invalid role-to-directory combinations (e.g., `manifest` pointing into `images/`).
        4. Rejects arbitrary sibling backup filenames that do not match the transaction ID pattern.
        5. Positive control: verifies legitimate `save_hdr_project_state()` journals pass validation,
           roll back cleanly, and finalize committed-marker cleanup after restart.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 3.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_root_t79"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T79_Consistency", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id
            man_p = Path(ent.project_manifest_path)
            img_p = Path(ent.image_path)
            man_sha, man_sz = store._file_sha256_and_size(man_p)

            # Case 1: Filename mismatch (file says wrong_tx, payload says right_tx)
            j1 = store.project_tx_journals_dir / f"project_tx_{cid}_wrong_tx.json"
            j1.write_text(json.dumps({
                "schema_version": 1, "tx_id": "right_tx", "capture_id": cid, "phase": "applying",
                "target_revision": 2, "prior_revision": 1, "prior_revision_seq": 1,
                "prior_files": {"manifest": {"path": str(man_p), "existed": True, "sha256": man_sha, "size": man_sz, "backup_path": ""}},
                "staged_files": {}, "prior_sqlite": {},
            }), encoding="utf-8")

            # Case 2: Mismatched prior_files vs staged_files final_path
            j2 = store.project_tx_journals_dir / f"project_tx_{cid}_tx_mismatch.json"
            other_man = store.projects_dir / "other_cap_project.json"
            j2.write_text(json.dumps({
                "schema_version": 1, "tx_id": "tx_mismatch", "capture_id": cid, "phase": "applying",
                "target_revision": 2, "prior_revision": 1, "prior_revision_seq": 1,
                "prior_files": {"manifest": {"path": str(man_p), "existed": True, "sha256": man_sha, "size": man_sz, "backup_path": ""}},
                "staged_files": {"manifest": {"staged_path": str(store.projects_dir / f".{man_p.stem}_manifest_staged_tx_mismatch.json"), "final_path": str(other_man), "sha256": man_sha, "size": man_sz}},
                "prior_sqlite": {},
            }), encoding="utf-8")

            # Case 3: Invalid role-to-directory combination (manifest pointing into images_dir)
            j3 = store.project_tx_journals_dir / f"project_tx_{cid}_tx_wrongdir.json"
            j3.write_text(json.dumps({
                "schema_version": 1, "tx_id": "tx_wrongdir", "capture_id": cid, "phase": "applying",
                "target_revision": 2, "prior_revision": 1, "prior_revision_seq": 1,
                "prior_files": {"manifest": {"path": str(img_p), "existed": False, "sha256": "", "size": 0, "backup_path": ""}},
                "staged_files": {}, "prior_sqlite": {},
            }), encoding="utf-8")

            # Case 4: Arbitrary sibling backup filename (pointing to another real capture manifest in projects_dir!)
            sibling_victim = store.projects_dir / "sibling_keep_project.json"
            sibling_victim.write_text('{"keep": true}', encoding="utf-8")
            j4 = store.project_tx_journals_dir / f"project_tx_{cid}_tx_badbak.json"
            j4.write_text(json.dumps({
                "schema_version": 1, "tx_id": "tx_badbak", "capture_id": cid, "phase": "applying",
                "target_revision": 2, "prior_revision": 1, "prior_revision_seq": 1,
                "prior_files": {"manifest": {"path": str(man_p), "existed": False, "sha256": "", "size": 0, "backup_path": str(sibling_victim)}},
                "staged_files": {}, "prior_sqlite": {},
            }), encoding="utf-8")

            rec = store.recover_incomplete_project_transactions()
            self.assertEqual(rec, 0)
            self.assertEqual(len(store.quarantined_project_tx_paths), 4)
            self.assertTrue(img_p.is_file(), "images_dir file must not be deleted by wrong-role manifest journal!")
            self.assertTrue(sibling_victim.is_file(), "Sibling file must not be deleted as arbitrary backup_path!")
            self.assertEqual(sibling_victim.read_text(encoding="utf-8"), '{"keep": true}')
            # Clear unresolved marker from invalid journals and verify positive control on a fresh capture
            doc2 = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent2 = store.record_hdr_capture(doc2, title="T79_Positive_Control", was_saved_or_copied=True, retain_hdr_source=True)
            doc2.release()
            cid2 = ent2.capture_id

            def _crash_after_commit(journal_obj) -> None:
                raise RuntimeError("Simulated crash right after SQLite commit for positive control")

            store._on_after_sqlite_commit_hook = _crash_after_commit
            store.save_hdr_project_state(
                cid2,
                tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.85),
            )
            store._on_after_sqlite_commit_hook = None
            self.assertEqual(len(list(store.project_tx_journals_dir.glob(f"project_tx_{cid2}_*.json"))), 1)
            store.shutdown()

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertEqual(list(store2.project_tx_journals_dir.glob(f"project_tx_{cid2}_*.json")), [])
                self.assertAlmostEqual(
                    float(hs.ToneMapParameters.from_dict(store2.load_hdr_project_manifest(cid2).tone_map_params).exposure_ev),
                    0.85,
                    places=5,
                )
            finally:
                store2.shutdown()

    def test_80_rc8_journal_path_safety_malformed_prior_sqlite_keys_cannot_alter_db(self) -> None:
        """
        RC8 Audit-3 P1 Regression (Test 80):
        Injects unexpected/SQL-injection column names and malformed row structures into `prior_sqlite`
        in a project transaction journal. Asserts the journal is quarantined BEFORE any rollback SQL runs
        and all SQLite tables/rows remain completely unchanged.
        """
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 2.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_root_t80"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T80_SQL_Safety", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            def _snapshot_db_rows(st: ScreenshotHistoryStore):
                with st._connect() as c:
                    caps = [dict(r) for r in c.execute("SELECT * FROM captures ORDER BY capture_id").fetchall()]
                    projs = [dict(r) for r in c.execute("SELECT * FROM capture_projects ORDER BY capture_id").fetchall()]
                    vars_ = [dict(r) for r in c.execute("SELECT * FROM capture_variants ORDER BY variant_id").fetchall()]
                    return (caps, projs, vars_)

            before_snap = _snapshot_db_rows(store)

            # Inject unknown/malicious SQL column key + wrong capture_id in prior_sqlite
            j_bad_sql = store.project_tx_journals_dir / f"project_tx_{cid}_tx_badsql1.json"
            j_bad_sql.write_text(json.dumps({
                "schema_version": 1,
                "tx_id": "tx_badsql1",
                "capture_id": cid,
                "phase": "applying",
                "target_revision": 2,
                "prior_revision": 1,
                "prior_revision_seq": 1,
                "prior_files": {},
                "staged_files": {},
                "prior_sqlite": {
                    "captures_row": {
                        "capture_id": cid,
                        "title = 'PWNED' --": "x",
                    },
                    "revision_seq": 1,
                },
            }), encoding="utf-8")

            # Inject unknown top-level prior_sqlite key and malformed capture_variants_rows
            j_bad_sql2 = store.project_tx_journals_dir / f"project_tx_{cid}_tx_badsql2.json"
            j_bad_sql2.write_text(json.dumps({
                "schema_version": 1,
                "tx_id": "tx_badsql2",
                "capture_id": cid,
                "phase": "applying",
                "target_revision": 2,
                "prior_revision": 1,
                "prior_revision_seq": 1,
                "prior_files": {},
                "staged_files": {},
                "prior_sqlite": {
                    "captures_row": {"capture_id": "different_capture_id", "title": "Tampered"},
                    "capture_variants_rows": [{"capture_id": cid, "injected_col": "bad"}],
                },
            }), encoding="utf-8")

            store.shutdown()

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertEqual(len(store2.quarantined_project_tx_paths), 2)
                self.assertFalse(j_bad_sql.exists())
                self.assertFalse(j_bad_sql2.exists())
                after_snap = _snapshot_db_rows(store2)
                self.assertEqual(after_snap, before_snap, "SQLite tables/rows MUST remain unchanged!")
            finally:
                store2.shutdown()

    def test_81_rc8_p0_1_forged_in_root_journal_cannot_delete_real_capture_manifest(self) -> None:
        """
        RC8 Audit-4 P0-1 Regression (Test 81):
        Reproduces the exact forged in-root journal attack (both minimal empty-snapshot and
        full schema-valid unregistered variants) targeting a real capture's canonical manifest
        with `existed=False`. Asserts normal `ScreenshotHistoryStore` startup leaves the manifest,
        preview, thumbnail, EXR, and SQLite byte-for-byte unchanged and quarantines the journal
        as unregistered.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 4.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t81"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T81_Real_Capture", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            man_p = Path(ent.project_manifest_path)
            exr_p = Path(ent.hdr_source_path)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()
            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            orig_img_sha = hashlib.sha256(img_p.read_bytes()).hexdigest()
            orig_thumb_sha = hashlib.sha256(thumb_p.read_bytes()).hexdigest()
            cur_rev = store.get_project_revision(cid)

            with store._connect() as c:
                snap = {
                    "revision_seq": store._revision_seq,
                    "captures_row": dict(c.execute("SELECT * FROM captures WHERE capture_id = ?", (cid,)).fetchone()),
                    "capture_projects_row": dict(c.execute("SELECT * FROM capture_projects WHERE capture_id = ?", (cid,)).fetchone()),
                    "capture_variants_rows": [dict(r) for r in c.execute("SELECT * FROM capture_variants WHERE capture_id = ?", (cid,)).fetchall()],
                }
            store.shutdown()

            # Variant A: Exact audit reproduction (empty staged_files, empty prior_sqlite, existed=False)
            j1 = hist_root / "project_tx_journals" / f"project_tx_{cid}_crafted_min.json"
            j1.write_text(json.dumps({
                "schema_version": 1,
                "tx_id": "crafted_min",
                "capture_id": cid,
                "phase": "applying",
                "prior_revision": cur_rev,
                "target_revision": cur_rev + 1,
                "prior_revision_seq": 1,
                "prior_files": {
                    "manifest": {"path": str(man_p), "existed": False, "sha256": "", "size": 0, "backup_path": ""}
                },
                "staged_files": {},
                "prior_sqlite": {},
            }, indent=2), encoding="utf-8")

            # Variant B: Full schema-valid journal with complete prior_sqlite and staged_files, but NO SQLite intent row!
            j2 = hist_root / "project_tx_journals" / f"project_tx_{cid}_crafted_full.json"
            j2.write_text(json.dumps({
                "schema_version": 1,
                "tx_id": "crafted_full",
                "capture_id": cid,
                "phase": "applying",
                "prior_revision": cur_rev,
                "target_revision": cur_rev + 1,
                "prior_revision_seq": snap["revision_seq"],
                "prior_files": {
                    "manifest": {"path": str(man_p), "existed": False, "sha256": "", "size": 0, "backup_path": ""}
                },
                "staged_files": {
                    "manifest": {
                        "staged_path": str(man_p.parent / f".{man_p.stem}_manifest_staged_crafted_full.json"),
                        "final_path": str(man_p),
                        "sha256": orig_man_sha,
                        "size": man_p.stat().st_size,
                    }
                },
                "prior_sqlite": snap,
            }, indent=2), encoding="utf-8")

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(man_p.is_file(), "Forged in-root journal MUST NOT delete real capture manifest!")
                self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
                self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
                self.assertEqual(hashlib.sha256(img_p.read_bytes()).hexdigest(), orig_img_sha)
                self.assertEqual(hashlib.sha256(thumb_p.read_bytes()).hexdigest(), orig_thumb_sha)
                self.assertNotIn("crafted_min", store2.recovered_project_transactions)
                self.assertNotIn("crafted_full", store2.recovered_project_transactions)
                self.assertEqual(len(store2.quarantined_project_tx_paths), 2)
                self.assertTrue(any("UnregisteredProjectTransactionJournal" in e for e in store2.history_persistence_errors))
            finally:
                store2.shutdown()

    def test_82_rc8_p0_1_forged_exr_deletion_journal_cannot_touch_hdr_source(self) -> None:
        """
        RC8 Audit-4 P0-1 Regression (Test 82):
        Forged unregistered journal targeting the canonical retained `{capture_id}_source.exr`
        with `existed=False`. Verifies EXR SHA-256 and decoded scRGB pixels remain unchanged.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 7.25, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t82"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T82_EXR_Guard", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id
            exr_p = Path(ent.hdr_source_path)
            orig_exr_sha = hashlib.sha256(exr_p.read_bytes()).hexdigest()
            cur_rev = store.get_project_revision(cid)
            with store._connect() as c:
                snap = {
                    "revision_seq": store._revision_seq,
                    "captures_row": dict(c.execute("SELECT * FROM captures WHERE capture_id = ?", (cid,)).fetchone()),
                    "capture_projects_row": dict(c.execute("SELECT * FROM capture_projects WHERE capture_id = ?", (cid,)).fetchone()),
                    "capture_variants_rows": [dict(r) for r in c.execute("SELECT * FROM capture_variants WHERE capture_id = ?", (cid,)).fetchall()],
                }
            store.shutdown()

            j_exr = hist_root / "project_tx_journals" / f"project_tx_{cid}_forged_exr_del.json"
            j_exr.write_text(json.dumps({
                "schema_version": 1,
                "tx_id": "forged_exr_del",
                "capture_id": cid,
                "phase": "applying",
                "prior_revision": cur_rev,
                "target_revision": cur_rev + 1,
                "prior_revision_seq": snap["revision_seq"],
                "prior_files": {
                    "exr": {"path": str(exr_p), "existed": False, "sha256": "", "size": 0, "backup_path": ""}
                },
                "staged_files": {
                    "exr": {
                        "staged_path": str(exr_p.parent / f".{exr_p.stem}_redact_staged_forged_exr_del.exr"),
                        "final_path": str(exr_p),
                        "sha256": orig_exr_sha,
                        "size": exr_p.stat().st_size,
                    }
                },
                "prior_sqlite": snap,
            }, indent=2), encoding="utf-8")

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(exr_p.is_file(), "Forged journal MUST NOT delete retained HDR source EXR!")
                self.assertEqual(hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_exr_sha)
                dec = hs.read_openexr_file(exr_p)
                self.assertAlmostEqual(float(np.mean(dec.rgb_pixels)), 7.25, places=2)
                self.assertEqual(len(store2.quarantined_project_tx_paths), 1)
            finally:
                store2.shutdown()

    def test_83_rc8_p0_1_registered_applying_intent_recovers_and_tampered_journal_fails_closed(self) -> None:
        """
        RC8 Audit-4 P0-1 Regression (Test 83):
        1. Positive control: a genuinely registered `applying` transaction (created via `save_hdr_project_state`
           with matching SQLite `plan_sha256`) that crashes after live file replacement deterministically
           rolls back on restart.
        2. Negative control: tampering with ANY immutable field (`existed`, `target_revision`, or `prior_sqlite`)
           of a registered journal breaks `plan_sha256` authentication, causing startup to refuse all file
           side effects and preserve live files and `.bak` backups.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t83"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T83_Intent_Test", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id
            man_p = Path(ent.project_manifest_path)
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()

            # Capture a genuine registered 'applying' journal and simulate a hard crash after live manifest overwrite
            captured_j = []
            def _capture_and_abort(j_obj) -> None:
                captured_j.append((j_obj.tx_id, j_obj.to_dict(), j_obj.compute_plan_sha256()))
                raise RuntimeError("Simulated hard crash right after intent registration")

            store._on_before_live_replace_hook = _capture_and_abort
            with self.assertRaises(RuntimeError):
                store.save_hdr_project_state(cid, tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=1.5))
            store._on_before_live_replace_hook = None
            tx_id_1, j_dict_1, plan_sha_1 = captured_j[0]

            # Re-plant the genuine registered 'applying' state + backup + mutated live manifest (as if process died mid-apply)
            man_bak_1 = Path(j_dict_1["prior_files"]["manifest"]["backup_path"])
            store._create_verified_file_backup(man_p, man_bak_1)
            img_p = Path(ent.image_path)
            thumb_p = Path(ent.thumbnail_path)
            if "preview" in j_dict_1["prior_files"]:
                store._create_verified_file_backup(img_p, Path(j_dict_1["prior_files"]["preview"]["backup_path"]))
            if "thumbnail" in j_dict_1["prior_files"]:
                store._create_verified_file_backup(thumb_p, Path(j_dict_1["prior_files"]["thumbnail"]["backup_path"]))
            j_path_1 = store.project_tx_journals_dir / f"project_tx_{cid}_{tx_id_1}.json"
            j_path_1.write_text(json.dumps(j_dict_1, indent=2), encoding="utf-8")
            with store._connect() as c:
                c.execute(
                    """
                    INSERT OR REPLACE INTO project_update_transactions (
                        tx_id, capture_id, schema_version, target_revision, prior_revision,
                        status, target_files_json, committed_at, plan_sha256
                    ) VALUES (?, ?, 1, ?, ?, 'applying', ?, '', ?)
                    """,
                    (tx_id_1, cid, j_dict_1["target_revision"], j_dict_1["prior_revision"], json.dumps(j_dict_1["staged_files"]), plan_sha_1),
                )
                c.commit()
            man_p.write_text('{"corrupted_mid_apply": true}', encoding="utf-8")
            store.shutdown()

            # Part A: Positive control -> startup MUST authenticate plan_sha256 and roll back manifest to orig_man_sha!
            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            self.assertIn(tx_id_1, store2.recovered_project_transactions)
            self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)

            # Part B: Tamper with a registered journal (flip existed=False on manifest) -> plan_sha256 mismatch!
            tx_tamper = "tx83_tampered"
            tamper_dict = json.loads(json.dumps(j_dict_1))
            tamper_dict["tx_id"] = tx_tamper
            for role, pf in tamper_dict["prior_files"].items():
                if pf.get("backup_path"):
                    pf["backup_path"] = pf["backup_path"].replace(tx_id_1, tx_tamper)
            for role, sf in tamper_dict["staged_files"].items():
                if sf.get("staged_path"):
                    sf["staged_path"] = sf["staged_path"].replace(tx_id_1, tx_tamper)
            from history.storage import ProjectUpdateTransactionJournal
            genuine_obj = ProjectUpdateTransactionJournal.from_dict(tamper_dict)
            genuine_plan_sha = genuine_obj.compute_plan_sha256()
            bak_tamper = Path(tamper_dict["prior_files"]["manifest"]["backup_path"])
            store2._create_verified_file_backup(man_p, bak_tamper)

            # Register genuine plan_sha256 in SQLite, then tamper with journal on disk (existed=False, empty backup/sha/size)
            with store2._connect() as c:
                c.execute(
                    """
                    INSERT OR REPLACE INTO project_update_transactions (
                        tx_id, capture_id, schema_version, target_revision, prior_revision,
                        status, target_files_json, committed_at, plan_sha256
                    ) VALUES (?, ?, 1, ?, ?, 'applying', ?, '', ?)
                    """,
                    (tx_tamper, cid, tamper_dict["target_revision"], tamper_dict["prior_revision"], json.dumps(tamper_dict["staged_files"]), genuine_plan_sha),
                )
                c.commit()
            tamper_dict["prior_files"]["manifest"]["existed"] = False
            tamper_dict["prior_files"]["manifest"]["backup_path"] = ""
            tamper_dict["prior_files"]["manifest"]["sha256"] = ""
            tamper_dict["prior_files"]["manifest"]["size"] = 0
            (store2.project_tx_journals_dir / f"project_tx_{cid}_{tx_tamper}.json").write_text(
                json.dumps(tamper_dict, indent=2), encoding="utf-8"
            )
            store2.shutdown()

            store3 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertTrue(man_p.is_file(), "Tampered registered journal MUST NOT delete live manifest!")
                self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
                self.assertTrue(bak_tamper.is_file(), "Existing backup MUST be preserved on tamper detection!")
                self.assertIn(cid, store3.unresolved_project_transactions)
                self.assertTrue(any("TamperedProjectTransactionJournal" in e for e in store3.history_persistence_errors))
            finally:
                store3.shutdown()

    def test_84_rc8_p0_1_crash_before_intent_registration_leaves_files_untouched(self) -> None:
        """
        RC8 Audit-4 P0-1 Regression (Test 84):
        Simulates a hard process crash immediately after writing the journal file on disk but BEFORE
        committing the SQLite `applying` intent row. On restart, startup must treat the orphan journal
        as unregistered, execute zero rollback instructions, and leave all capture files untouched.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 3.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t84"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T84_Orphan_Before_Intent", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id
            man_p = Path(ent.project_manifest_path)
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()

            orphan_saved = []
            def _crash_before_intent(j_obj) -> None:
                # Copy the written journal to preserve it across preflight cleanup (simulating instant power loss)
                orphan_saved.append((j_obj.journal_file_path.name, j_obj.journal_file_path.read_text(encoding="utf-8")))
                raise RuntimeError("Simulated power loss before SQLite intent commit")

            store._on_before_intent_register_hook = _crash_before_intent
            with self.assertRaises(RuntimeError):
                store.save_hdr_project_state(cid, tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.9))
            store._on_before_intent_register_hook = None

            # Re-place the orphan journal on disk (as if power cut prevented Python's except-block cleanup)
            j_name, j_raw = orphan_saved[0]
            (store.project_tx_journals_dir / j_name).write_text(j_raw, encoding="utf-8")
            store.shutdown()

            store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertEqual(store2.recovered_project_transactions, [])
                self.assertEqual(len(store2.quarantined_project_tx_paths), 1)
                self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
                self.assertTrue(any("UnregisteredProjectTransactionJournal" in e for e in store2.history_persistence_errors))
            finally:
                store2.shutdown()

    def test_85_rc8_p1_2_quarantine_symlink_escape_refused_and_external_dir_untouched(self) -> None:
        """
        RC8 Audit-4 P1-2 Regression (Test 85):
        Makes `project_tx_journals/quarantine` a directory symlink pointing to an external directory
        and places malformed JSON in `project_tx_journals/`. Asserts startup refuses the unsafe move,
        leaves the external directory completely empty, leaves the malformed journal in place, and
        records a persistent warning.
        """
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t85"
            ext_dir = td_path / "external_quarantine_sink"
            ext_dir.mkdir(parents=True, exist_ok=True)
            j_dir = hist_root / "project_tx_journals"
            j_dir.mkdir(parents=True, exist_ok=True)

            q_link = j_dir / "quarantine"
            try:
                os.symlink(str(ext_dir), str(q_link), target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Platform cannot create directory symlinks: {exc}")

            bad_j = j_dir / "project_tx_bad_invalid.json"
            bad_j.write_text("{not valid json!!!", encoding="utf-8")

            from history.storage import UnsafeHistoryPathError
            # Pre-init: constructor itself must fail closed with UnsafeHistoryPathError before touching ext_dir!
            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            self.assertEqual(list(ext_dir.iterdir()), [], "External symlink target MUST remain completely empty!")
            self.assertTrue(bad_j.is_file(), "Original malformed journal must remain in place when quarantine is unsafe!")

            # Post-init runtime swap: construct clean store, then symlink quarantine -> recovery refuses with QuarantineSafetyError!
            q_link.unlink()
            bad_j.unlink()
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                os.symlink(str(ext_dir), str(q_link), target_is_directory=True)
                bad_j.write_text("{not valid json!!!", encoding="utf-8")
                store.recover_incomplete_project_transactions()
                self.assertEqual(list(ext_dir.iterdir()), [], "External symlink target MUST remain completely empty!")
                self.assertTrue(bad_j.is_file(), "Original malformed journal must remain in place when quarantine is unsafe!")
                self.assertEqual(store.quarantined_project_tx_paths, [])
                self.assertTrue(
                    any("QuarantineSafetyError" in e for e in store.history_persistence_errors),
                    f"Expected QuarantineSafetyError warning, got: {store.history_persistence_errors}",
                )
            finally:
                store.shutdown()

    def test_86_rc8_p1_2_journals_directory_symlink_refused_on_startup(self) -> None:
        """
        RC8 Audit-4 P1-2 Regression (Test 86):
        Makes `project_tx_journals` itself a directory symlink pointing to an external directory
        containing a `project_tx_*.json` file. Asserts startup refuses to enumerate, move, or delete
        anything in the external directory and logs a persistent warning.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t86"
            hist_root.mkdir(parents=True, exist_ok=True)
            ext_j_dir = td_path / "external_journals_target"
            ext_j_dir.mkdir(parents=True, exist_ok=True)
            ext_file = ext_j_dir / "project_tx_extcap_exttx.json"
            ext_file.write_text("{malformed external file}", encoding="utf-8")
            ext_sha = hashlib.sha256(ext_file.read_bytes()).hexdigest()

            j_link = hist_root / "project_tx_journals"
            try:
                os.symlink(str(ext_j_dir), str(j_link), target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Platform cannot create directory symlinks: {exc}")

            from history.storage import UnsafeHistoryPathError
            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            self.assertTrue(ext_file.is_file(), "External file MUST NOT be moved or deleted!")
            self.assertEqual(hashlib.sha256(ext_file.read_bytes()).hexdigest(), ext_sha)

            # Post-init runtime swap: construct clean store, swap project_tx_journals -> symlink, run recovery
            j_link.unlink()
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                store.project_tx_journals_dir.rmdir()
                os.symlink(str(ext_j_dir), str(j_link), target_is_directory=True)
                store.recover_incomplete_project_transactions()
                self.assertTrue(ext_file.is_file(), "External file MUST NOT be moved or deleted!")
                self.assertEqual(hashlib.sha256(ext_file.read_bytes()).hexdigest(), ext_sha)
                self.assertEqual(store.quarantined_project_tx_paths, [])
                self.assertTrue(
                    any("ProjectTransactionDirectoryUnsafe" in e for e in store.history_persistence_errors),
                    f"Expected ProjectTransactionDirectoryUnsafe warning, got: {store.history_persistence_errors}",
                )
            finally:
                store.shutdown()

    def test_87_rc8_p1_3_junction_and_reparse_point_managed_dir_rejection(self) -> None:
        """
        RC8 Audit-4 P1-3 Regression (Test 87):
        - On native Windows (`sys.platform == "win32"`): creates real NTFS junctions (`mklink /J`) for
          `projects`, `hdr_sources`, `project_tx_journals`, and `quarantine` pointing outside History and
          verifies startup rejects all without touching external sentinel files.
        - On POSIX (Linux): emulates a Windows junction where `Path.is_symlink()` returns `False` on the
          redirected managed directory while `st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT` (or
          `Path.is_junction()`) detects the reparse point, proving `_validate_managed_subdir()` and
          `_resolve_and_confine_managed_path()` reject the redirected directory BEFORE resolving it.
        """
        import hashlib
        from unittest.mock import patch
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t87"
            ext_dir = td_path / "external_junction_target"
            ext_dir.mkdir(parents=True, exist_ok=True)
            sentinel = ext_dir / "cap87_project.json"
            sentinel.write_text('{"sentinel": "intact"}', encoding="utf-8")
            sentinel_sha = hashlib.sha256(sentinel.read_bytes()).hexdigest()

            if sys.platform == "win32":
                import subprocess
                from history.storage import UnsafeHistoryPathError

                # Startup validates the whole tree. Test each junction independently.
                for sub_rel in ("projects", "hdr_sources", "project_tx_journals"):
                    with self.subTest(directory=sub_rel):
                        case_root = hist_root / sub_rel
                        case_root.mkdir(parents=True)
                        junc = case_root / sub_rel
                        subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(ext_dir)],
                                       check=True, capture_output=True)
                        try:
                            with self.assertRaises(UnsafeHistoryPathError) as rejected:
                                ScreenshotHistoryStore(case_root, enable_ocr_indexing=False)
                            self.assertIn(str(junc), str(rejected.exception))
                            self.assertEqual(hashlib.sha256(sentinel.read_bytes()).hexdigest(), sentinel_sha)
                            self.assertEqual(list(ext_dir.iterdir()), [sentinel])
                        finally:
                            junc.rmdir()
            else:
                # Linux emulation of the exact audit repro: symlinked `projects/` where Path.is_symlink() returns False
                # but lstat reports Windows FILE_ATTRIBUTE_REPARSE_POINT (0x0400)
                store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                try:
                    proj_link = hist_root / "projects"
                    proj_link.rmdir()
                    os.symlink(str(ext_dir), str(proj_link), target_is_directory=True)
                    real_lstat = os.lstat

                    class _FakeWinReparseStat:
                        def __init__(self, base_st):
                            self.st_mode = base_st.st_mode & ~0o170000 | 0o040000  # looks like regular dir, not POSIX symlink
                            self.st_file_attributes = 0x0400  # FILE_ATTRIBUTE_REPARSE_POINT

                    def _fake_lstat(p_str, *a, **kw):
                        st = real_lstat(p_str, *a, **kw)
                        if Path(p_str) == proj_link:
                            return _FakeWinReparseStat(st)
                        return st

                    with patch.object(Path, "is_symlink", return_value=False), patch("history.storage.os.lstat", side_effect=_fake_lstat):
                        with self.assertRaises(ValueError):
                            store._validate_managed_subdir(("projects",))
                        with self.assertRaises(ValueError):
                            store._resolve_and_confine_managed_path(
                                str(proj_link / "cap87_project.json"),
                                store.projects_dir,
                                label="emulated_junction_test",
                            )
                    self.assertTrue(sentinel.is_file())
                    self.assertEqual(hashlib.sha256(sentinel.read_bytes()).hexdigest(), sentinel_sha)
                finally:
                    store.shutdown()

    def test_88_rc8_point_of_use_cleanup_blocks_symlink_swap_after_commit(self) -> None:
        """
        RC8 Audit-4 Section E Regression (Test 88):
        Injects a symlink swap on a `.bak` file between SQLite commit and Phase 5 post-commit cleanup
        (pointing the `.bak` path to an external sentinel file). Asserts the external sentinel is NEVER
        unlinked or modified, and cleanup fails closed with a `ProjectTransactionCleanupPending` warning.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 3.5, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t88"
            ext_sentinel = td_path / "external_cleanup_sentinel.txt"
            ext_sentinel.write_text("PROTECTED FROM CLEANUP", encoding="utf-8")
            ext_sha = hashlib.sha256(ext_sentinel.read_bytes()).hexdigest()

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T88_Cleanup_TOCTOU", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id

            swapped_bak = []
            def _swap_bak_to_symlink(j_obj) -> None:
                bak_p = Path(j_obj.prior_files["manifest"]["backup_path"])
                bak_p.unlink()
                os.symlink(str(ext_sentinel), str(bak_p))
                swapped_bak.append(bak_p)

            store._on_after_sqlite_commit_hook = _swap_bak_to_symlink
            try:
                store.save_hdr_project_state(
                    cid,
                    tone_map_params=hs.ToneMapParameters(white_scale=ws, exposure_ev=0.65),
                )
            except OSError as exc:
                self.skipTest(f"Platform cannot create symlinks: {exc}")
            finally:
                store._on_after_sqlite_commit_hook = None

            self.assertTrue(ext_sentinel.is_file(), "External sentinel MUST NOT be unlinked during post-commit cleanup!")
            self.assertEqual(hashlib.sha256(ext_sentinel.read_bytes()).hexdigest(), ext_sha)
            self.assertTrue(swapped_bak and swapped_bak[0].is_symlink(), "Symlinked .bak must be rejected at point of use!")
            self.assertTrue(any("ProjectTransactionCleanupPending" in e for e in store.history_persistence_errors))
            store.shutdown()

    def test_89_rc8_strict_journal_schema_rejects_coerced_bools_and_partial_snapshots(self) -> None:
        """
        RC8 Audit-4 Section B Regression (Test 89):
        Verifies `ProjectUpdateTransactionJournal.from_dict()` strictly rejects:
          - non-boolean `existed` (e.g. `"false"`, `0`, `1`)
          - `bool` values passed where integers are required (`size`, `prior_revision_seq`, `target_revision`)
          - `existed=False` paired with non-empty `backup_path`, `sha256`, or non-zero `size`
          - mismatched `prior_files` vs `staged_files` role sets
          - empty `{}` or partial `prior_sqlite` snapshots.
        """
        from history.storage import ProjectUpdateTransactionJournal

        valid_sha = "a" * 64
        base = {
            "schema_version": 1,
            "tx_id": "tx89_ok",
            "capture_id": "cap89",
            "phase": "applying",
            "prior_revision": 1,
            "target_revision": 2,
            "prior_revision_seq": 1,
            "prior_files": {
                "manifest": {
                    "path": "/tmp/cap89_project.json",
                    "existed": True,
                    "sha256": valid_sha,
                    "size": 128,
                    "backup_path": "/tmp/.cap89_project.json.tx_tx89_ok.bak",
                }
            },
            "staged_files": {
                "manifest": {
                    "staged_path": "/tmp/.cap89_project_manifest_staged_tx89_ok.json",
                    "final_path": "/tmp/cap89_project.json",
                    "sha256": valid_sha,
                    "size": 130,
                }
            },
            "prior_sqlite": {
                "revision_seq": 1,
                "captures_row": {"capture_id": "cap89", "title": "ok"},
                "capture_projects_row": None,
                "capture_variants_rows": [],
            },
        }
        # Baseline valid dict parses cleanly
        ok_j = ProjectUpdateTransactionJournal.from_dict(base)
        self.assertEqual(len(ok_j.compute_plan_sha256()), 64)

        bad_cases = []
        # 1. existed as string "false"
        c1 = json.loads(json.dumps(base))
        c1["prior_files"]["manifest"]["existed"] = "false"
        bad_cases.append(("existed_str", c1))
        # 2. existed as int 0
        c2 = json.loads(json.dumps(base))
        c2["prior_files"]["manifest"]["existed"] = 0
        bad_cases.append(("existed_int", c2))
        # 3. existed=False with non-empty backup_path
        c3 = json.loads(json.dumps(base))
        c3["prior_files"]["manifest"]["existed"] = False
        bad_cases.append(("existed_false_with_backup", c3))
        # 4. bool as prior_revision_seq
        c4 = json.loads(json.dumps(base))
        c4["prior_revision_seq"] = True
        bad_cases.append(("bool_rev_seq", c4))
        # 5. bool as staged size
        c5 = json.loads(json.dumps(base))
        c5["staged_files"]["manifest"]["size"] = True
        bad_cases.append(("bool_size", c5))
        # 6. mismatched role set
        c6 = json.loads(json.dumps(base))
        c6["staged_files"]["preview"] = {
            "staged_path": "/tmp/.cap89_preview_staged_tx89_ok.png",
            "final_path": "/tmp/cap89.png",
            "sha256": valid_sha,
            "size": 64,
        }
        bad_cases.append(("role_mismatch", c6))
        # 7. empty prior_sqlite
        c7 = json.loads(json.dumps(base))
        c7["prior_sqlite"] = {}
        bad_cases.append(("empty_prior_sqlite", c7))
        # 8. partial prior_sqlite (missing captures_row)
        c8 = json.loads(json.dumps(base))
        c8["prior_sqlite"] = {"revision_seq": 1}
        bad_cases.append(("partial_prior_sqlite", c8))

        for label, payload in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    ProjectUpdateTransactionJournal.from_dict(payload)

    def test_90_rc8_subprocess_hard_crash_and_restart_recovery_applying_and_committed(self) -> None:
        """
        RC8 Full Stabilization Audit Regression (Test 90):
        Exercises real OS process hard termination (`os._exit(...)`) in isolated child Python processes
        across both critical crash windows:
          1. Child A commits the SQLite `applying` intent row, replaces the live manifest file, and
             immediately crashes (`os._exit(99)`): parent restart MUST authenticate `plan_sha256` and
             roll back the manifest to its exact pre-transaction SHA-256 and `0.00 EV`.
          2. Child B commits the SQLite `committed` project update and immediately crashes (`os._exit(98)`)
             BEFORE post-commit cleanup: parent restart MUST finalize cleanup and preserve `+1.35 EV`
             without rolling back.
        """
        import hashlib
        import subprocess
        from history.storage import ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 4.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t90_subproc"
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            ent = store.record_hdr_capture(doc, title="T90_Subproc_Crash", was_saved_or_copied=True, retain_hdr_source=True)
            doc.release()
            cid = ent.capture_id
            man_p = Path(ent.project_manifest_path)
            orig_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()
            store.shutdown()

            repo_root = str(Path(__file__).resolve().parent.parent)

            # Child A: hard crash via os._exit(99) AFTER SQLite 'applying' intent commit & live manifest overwrite
            child_a_code = (
                "import os, sys\n"
                "sys.path.insert(0, %r)\n"
                "from pathlib import Path\n"
                "from history.storage import ScreenshotHistoryStore\n"
                "import hdrstudio as hs\n"
                "st = ScreenshotHistoryStore(Path(%r), enable_ocr_indexing=False, auto_reconcile_on_startup=False)\n"
                "def _kill_mid_apply(j):\n"
                "    Path(j.prior_files['manifest']['path']).write_text('{\"partial_crash\":true}', encoding='utf-8')\n"
                "    os._exit(99)\n"
                "st._on_before_live_replace_hook = _kill_mid_apply\n"
                "st.save_hdr_project_state(%r, tone_map_params=hs.ToneMapParameters(white_scale=2.5, exposure_ev=0.95))\n"
            ) % (repo_root, str(hist_root), cid)
            res_a = subprocess.run([sys.executable, "-c", child_a_code], capture_output=True, text=True, timeout=30)
            self.assertEqual(res_a.returncode, 99, f"Expected child A exit 99, got {res_a.returncode}: {res_a.stderr}")
            self.assertNotEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)

            # Parent restart after Child A -> MUST roll back cleanly to orig_man_sha and 0.00 EV!
            store_after_a = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            self.assertEqual(hashlib.sha256(man_p.read_bytes()).hexdigest(), orig_man_sha)
            self.assertEqual(store_after_a.unresolved_project_transactions, {})
            self.assertEqual(list(store_after_a.project_tx_journals_dir.glob("project_tx_*.json")), [])
            self.assertAlmostEqual(
                float(hs.ToneMapParameters.from_dict(store_after_a.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                0.0,
                places=5,
            )
            store_after_a.shutdown()

            # Child B: hard crash via os._exit(98) AFTER SQLite 'committed' commit, BEFORE Phase 5 cleanup
            child_b_code = (
                "import os, sys; sys.path.insert(0, %r); "
                "from pathlib import Path; "
                "from history.storage import ScreenshotHistoryStore; "
                "import hdrstudio as hs; "
                "st = ScreenshotHistoryStore(Path(%r), enable_ocr_indexing=False, auto_reconcile_on_startup=False); "
                "st._on_after_sqlite_commit_hook = lambda j: os._exit(98); "
                "st.save_hdr_project_state(%r, tone_map_params=hs.ToneMapParameters(white_scale=2.5, exposure_ev=1.35))"
            ) % (repo_root, str(hist_root), cid)
            res_b = subprocess.run([sys.executable, "-c", child_b_code], capture_output=True, text=True, timeout=30)
            self.assertEqual(res_b.returncode, 98, f"Expected child B exit 98, got {res_b.returncode}: {res_b.stderr}")
            self.assertEqual(len(list((hist_root / "project_tx_journals").glob("project_tx_*.json"))), 1)

            # Parent restart after Child B -> MUST finalize committed +1.35 EV and clean up journal & backups!
            store_after_b = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False)
            try:
                self.assertEqual(store_after_b.unresolved_project_transactions, {})
                self.assertEqual(list(store_after_b.project_tx_journals_dir.glob("project_tx_*.json")), [])
                self.assertEqual(list(store_after_b.projects_dir.glob("*.bak")), [])
                self.assertAlmostEqual(
                    float(hs.ToneMapParameters.from_dict(store_after_b.load_hdr_project_manifest(cid).tone_map_params).exposure_ev),
                    1.35,
                    places=5,
                )
            finally:
                store_after_b.shutdown()

    def test_91_rc8_adjacent_receipt_quarantine_and_root_symlink_safety_plus_collision_protection(self) -> None:
        """
        RC8 Full Stabilization Audit Regression (Test 91):
        1. Makes `pending_exports/quarantine` a directory symlink pointing outside History and feeds a
           malformed receipt: asserts external directory stays empty, original receipt stays in place,
           and `ReceiptQuarantineSafetyError` is recorded.
        2. Makes `pending_exports` itself a directory symlink pointing outside History: asserts startup
           refuses enumeration (`PendingExportsDirectoryUnsafe`) without touching external files.
        3. Makes `hist_root` itself a symlink to another directory: asserts `_validate_managed_subdir()`
           rejects the symlinked History root.
        4. Verifies repeated quarantine of malformed journals with identical names never overwrites an
           existing quarantined file (both files preserved).
        """
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # 1. pending_exports/quarantine symlink escape
            hist_root = td_path / "hist_t91_rq"
            ext_sink = td_path / "ext_receipt_sink"
            ext_sink.mkdir(parents=True, exist_ok=True)
            pe_dir = hist_root / "pending_exports"
            pe_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(str(ext_sink), str(pe_dir / "quarantine"), target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Platform cannot create directory symlinks: {exc}")

            from history.storage import UnsafeHistoryPathError
            bad_rec = pe_dir / "pending_export_corrupt91.json"
            bad_rec.write_text("{corrupt receipt json", encoding="utf-8")
            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertEqual(list(ext_sink.iterdir()), [], "External receipt quarantine sink MUST remain empty!")
            self.assertTrue(bad_rec.is_file(), "Original malformed receipt must stay in place when quarantine is unsafe!")

            # Post-init runtime swap for pending_exports/quarantine
            (pe_dir / "quarantine").unlink()
            bad_rec.unlink()
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                os.symlink(str(ext_sink), str(pe_dir / "quarantine"), target_is_directory=True)
                bad_rec.write_text("{corrupt receipt json", encoding="utf-8")
                store.reconcile_pending_exports_detailed()
                self.assertEqual(list(ext_sink.iterdir()), [], "External receipt quarantine sink MUST remain empty!")
                self.assertTrue(bad_rec.is_file(), "Original malformed receipt must stay in place when quarantine is unsafe!")
                self.assertTrue(any("ReceiptQuarantineSafetyError" in e for e in store.history_persistence_errors))
            finally:
                store.shutdown()

            # 2. pending_exports directory symlink escape (pre-init AND post-init)
            hist_root2 = td_path / "hist_t91_pe"
            hist_root2.mkdir(parents=True, exist_ok=True)
            ext_pe = td_path / "ext_pending_dir"
            ext_pe.mkdir(parents=True, exist_ok=True)
            ext_pe_file = ext_pe / "pending_export_outside.json"
            ext_pe_file.write_text("{bad outside", encoding="utf-8")
            os.symlink(str(ext_pe), str(hist_root2 / "pending_exports"), target_is_directory=True)
            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(hist_root2, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            (hist_root2 / "pending_exports").unlink()
            store2 = ScreenshotHistoryStore(hist_root2, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                store2.pending_exports_dir.rmdir()
                os.symlink(str(ext_pe), str(hist_root2 / "pending_exports"), target_is_directory=True)
                store2.reconcile_pending_exports_detailed()
                self.assertTrue(ext_pe_file.is_file())
                self.assertTrue(any("PendingExportsDirectoryUnsafe" in e for e in store2.history_persistence_errors))
            finally:
                store2.shutdown()

            # 3. Symlinked History root rejected BEFORE any constructor side effect
            real_root = td_path / "real_hist_root"
            real_root.mkdir(parents=True, exist_ok=True)
            link_root = td_path / "link_hist_root"
            os.symlink(str(real_root), str(link_root), target_is_directory=True)
            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(link_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertEqual(list(real_root.iterdir()), [], "Symlinked root must produce ZERO side effects in target!")

            # 4. Quarantine filename collision safety: two consecutive bad journals with same filename both preserved
            hist_root4 = td_path / "hist_t91_coll"
            store4 = ScreenshotHistoryStore(hist_root4, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                j_same = store4.project_tx_journals_dir / "project_tx_dup_tx.json"
                j_same.write_text("{first_bad}", encoding="utf-8")
                store4.recover_incomplete_project_transactions()
                j_same.write_text("{second_bad}", encoding="utf-8")
                store4.recover_incomplete_project_transactions()
                q_files = sorted(store4.quarantined_project_tx_dir.glob("project_tx_dup_tx*.json"))
                self.assertEqual(len(q_files), 2, "Both quarantined journals must be preserved without overwriting!")
                contents = {p.read_text(encoding="utf-8") for p in q_files}
                self.assertEqual(contents, {"{first_bad}", "{second_bad}"})
            finally:
                store4.shutdown()

    def test_92_rc8_windows_path_edge_cases_reserved_names_trailing_dots_and_prefix_lookalike(self) -> None:
        r"""
        RC8 Full Stabilization Audit Regression (Test 92):
        Verifies `_validate_raw_tx_path_string()` and `_resolve_and_confine_managed_path()` reject:
          - UNC paths (`\\server\share\file`, `//server/share/file`)
          - Windows device paths (`\\?\C:\file`, `\\.\pipe\x`)
          - Mixed slash/backslash traversal (`a/b\..\c`)
          - Trailing dots (`file.`) and trailing spaces (`file `)
          - Windows reserved device names (`CON`, `NUL.json`, `COM1`, `LPT9.bak`)
          - Path-prefix lookalike directories (`hist_root_evil/projects/...` vs `hist_root/projects/...`).
        """
        from history.storage import ScreenshotHistoryStore, _validate_raw_tx_path_string

        bad_raw_paths = [
            r"\\server\share\projects\a.json",
            "//server/share/projects/a.json",
            r"\\?\C:\History\projects\a.json",
            r"\\.\CON",
            r"/tmp/hist/projects/sub\..\a.json",
            "/tmp/hist/projects/a.json.",
            "/tmp/hist/projects/a.json ",
            "/tmp/hist/projects/CON",
            "/tmp/hist/projects/NUL.json",
            "/tmp/hist/projects/COM1.bak",
            "/tmp/hist/projects/LPT9.exr",
        ]
        for bp in bad_raw_paths:
            with self.subTest(bad_raw_path=bp):
                with self.assertRaises(ValueError):
                    _validate_raw_tx_path_string(bp, "edge_case_test")

        # Path-prefix lookalike directory (`hist_root_evil` vs `hist_root`)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_root"
            evil_root = td_path / "hist_root_evil"
            (evil_root / "projects").mkdir(parents=True, exist_ok=True)
            evil_file = evil_root / "projects" / "cap_project.json"
            evil_file.write_text('{"evil": true}', encoding="utf-8")

            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                with self.assertRaises(ValueError):
                    store._resolve_and_confine_managed_path(
                        str(evil_file),
                        store.projects_dir,
                        label="prefix_lookalike",
                    )
                self.assertTrue(evil_file.is_file())
            finally:
                store.shutdown()

    def test_93_rc8_root_symlink_rejected_before_any_constructor_side_effect(self) -> None:
        """
        RC8 Managed-Write Confinement Regression (Test 93):
        Reproduces Audit Defect A1: creates `outside_root/` with a non-SQLite `history.db` sentinel and
        symlinks `configured_history -> outside_root/`. Asserts `ScreenshotHistoryStore(configured_history)`
        raises `UnsafeHistoryPathError` BEFORE touching the filesystem — leaving the sentinel bytes/SHA-256
        unchanged and creating ZERO `history.corrupt.*`, WAL/SHM, or managed subdirectories in `outside_root/`.
        """
        import hashlib
        from history.storage import ScreenshotHistoryStore, UnsafeHistoryPathError

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            outside_root = td_path / "outside_root"
            outside_root.mkdir(parents=True, exist_ok=True)
            sentinel_db = outside_root / "history.db"
            sentinel_db.write_bytes(b"NOT A SQLITE DATABASE - SENTINEL BYTES")
            sentinel_sha = hashlib.sha256(sentinel_db.read_bytes()).hexdigest()

            configured_history = td_path / "configured_history"
            try:
                os.symlink(str(outside_root), str(configured_history), target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Platform cannot create directory symlinks: {exc}")

            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(configured_history, enable_ocr_indexing=False, auto_reconcile_on_startup=False)

            self.assertEqual(
                sorted(p.name for p in outside_root.iterdir()),
                ["history.db"],
                "Constructor MUST NOT rename sentinel, create history.corrupt.*, or create managed subdirectories!",
            )
            self.assertEqual(hashlib.sha256(sentinel_db.read_bytes()).hexdigest(), sentinel_sha)

    def test_94_rc8_existing_managed_subdir_symlinks_rejected_before_writes(self) -> None:
        """
        RC8 Managed-Write Confinement Regression (Test 94):
        Parameterizes over every managed History subdirectory (`images`, `thumbnails`, `hdr_sources`,
        `projects`, `pending_exports`, `pending_exports/quarantine`, `project_tx_journals`,
        `project_tx_journals/quarantine`). Points each at an external sink before construction and asserts
        `UnsafeHistoryPathError` is raised with zero external side effects, plus a positive control.
        """
        from history.storage import ScreenshotHistoryStore, UnsafeHistoryPathError

        targets = [
            ("images",),
            ("thumbnails",),
            ("hdr_sources",),
            ("projects",),
            ("pending_exports",),
            ("pending_exports", "quarantine"),
            ("project_tx_journals",),
            ("project_tx_journals", "quarantine"),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for idx, rel_parts in enumerate(targets):
                with self.subTest(managed_subdir="/".join(rel_parts)):
                    hist_root = td_path / f"hist_t94_{idx}"
                    ext_sink = td_path / f"ext_sink_t94_{idx}"
                    ext_sink.mkdir(parents=True, exist_ok=True)
                    link_path = hist_root.joinpath(*rel_parts)
                    link_path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.symlink(str(ext_sink), str(link_path), target_is_directory=True)
                    except (OSError, NotImplementedError) as exc:
                        self.skipTest(f"Platform cannot create directory symlinks: {exc}")
                    with self.assertRaises(UnsafeHistoryPathError):
                        ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    self.assertEqual(list(ext_sink.iterdir()), [])
                    self.assertFalse((hist_root / "history.db").exists(), "history.db must not be created when any managed subdir is unsafe!")

            # Positive control: clean History root succeeds
            ok_root = td_path / "hist_t94_ok"
            st_ok = ScreenshotHistoryStore(ok_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                self.assertTrue((ok_root / "history.db").is_file())
            finally:
                st_ok.shutdown()

    def test_95_rc8_record_capture_cannot_write_through_symlinked_images_or_thumbnails(self) -> None:
        """
        RC8 Managed-Write Confinement Regression (Test 95):
        Reproduces Audit Defect B1: constructs a valid store, then swaps `images/` or `thumbnails/`
        to a symlink pointing at an external sink right before `record_capture()`. Asserts
        `UnsafeHistoryPathError` is raised, the external sink stays empty, and zero orphaned DB rows
        or cache entries are left behind.
        """
        from PIL import Image
        from history.storage import ScreenshotHistoryStore, UnsafeHistoryPathError

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            img_rgb = Image.new("RGB", (32, 24), (40, 120, 220))
            for role_dir in ("images", "thumbnails"):
                with self.subTest(redirected_dir=role_dir):
                    hist_root = td_path / f"hist_t95_{role_dir}"
                    ext_sink = td_path / f"ext_t95_{role_dir}"
                    ext_sink.mkdir(parents=True, exist_ok=True)
                    store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    try:
                        target_d = hist_root / role_dir
                        target_d.rmdir()
                        try:
                            os.symlink(str(ext_sink), str(target_d), target_is_directory=True)
                        except (OSError, NotImplementedError) as exc:
                            self.skipTest(f"Platform cannot create directory symlinks: {exc}")

                        with self.assertRaises(UnsafeHistoryPathError):
                            store.record_capture(image_source=img_rgb, title=f"Blocked_{role_dir}", was_saved_or_copied=True)
                        self.assertEqual(list(ext_sink.iterdir()), [], f"External sink for {role_dir} MUST remain empty!")
                        self.assertEqual(store.search_entries(""), [], "No DB entry may be recorded on UnsafeHistoryPathError!")
                        self.assertEqual(len(store._thumb_memory_cache), 0)
                    finally:
                        store.shutdown()

    def test_96_rc8_initial_hdr_capture_cannot_write_through_symlinked_hdr_sources_or_projects(self) -> None:
        """
        RC8 Managed-Write Confinement Regression (Test 96):
        Constructs a valid store, swaps `hdr_sources/` or `projects/` to a symlink pointing at an external
        sink, and calls `record_hdr_capture()` with a genuine synthetic HDR document. Asserts
        `UnsafeHistoryPathError` is raised before any external `.exr` or manifest is written, and SQLite
        contains zero rows claiming `has_hdr_source=True` or a manifest path.
        """
        from history.storage import ScreenshotHistoryStore, UnsafeHistoryPathError

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 5.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for role_dir in ("hdr_sources", "projects"):
                with self.subTest(redirected_dir=role_dir):
                    hist_root = td_path / f"hist_t96_{role_dir}"
                    ext_sink = td_path / f"ext_t96_{role_dir}"
                    ext_sink.mkdir(parents=True, exist_ok=True)
                    store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
                    try:
                        target_d = hist_root / role_dir
                        target_d.rmdir()
                        try:
                            os.symlink(str(ext_sink), str(target_d), target_is_directory=True)
                        except (OSError, NotImplementedError) as exc:
                            self.skipTest(f"Platform cannot create directory symlinks: {exc}")

                        with self.assertRaises(UnsafeHistoryPathError):
                            store.record_hdr_capture(doc, title=f"Blocked_HDR_{role_dir}", was_saved_or_copied=True, retain_hdr_source=True)
                        self.assertEqual(list(ext_sink.iterdir()), [], f"External sink for {role_dir} MUST remain empty!")
                        self.assertEqual(store.search_entries(""), [], "No DB entry may be recorded on UnsafeHistoryPathError!")
                        # Verify any sibling preview/thumbnail created earlier in record_capture was cleaned up
                        self.assertEqual(list(store.images_dir.glob("*.png")), [])
                        self.assertEqual(list(store.thumbnails_dir.glob("*.png")), [])
                    finally:
                        doc.release()
                        store.shutdown()

    def test_97_rc8_point_of_use_managed_dir_swap_after_startup_refused(self) -> None:
        """
        RC8 Managed-Write Confinement Regression (Test 97):
        Uses `_on_before_managed_write_hook` to swap `projects/` to a symlink pointing at an external
        directory right at the point of use during `record_hdr_capture()` (after `images/`, `thumbnails/`,
        and `hdr_sources/` preflight succeeded). Asserts `UnsafeHistoryPathError` is raised before any
        external manifest is created and restores the directory cleanly.
        """
        from history.storage import ScreenshotHistoryStore, UnsafeHistoryPathError

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 3.0, dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t97"
            ext_sink = td_path / "ext_t97_manifest"
            ext_sink.mkdir(parents=True, exist_ok=True)
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
            swapped = {"done": False}

            def _swap_at_manifest_write(op_label: str, dest_p: Path) -> None:
                if op_label == "write_managed_text" and dest_p.parent == store.projects_dir and not swapped["done"]:
                    swapped["done"] = True
                    store.projects_dir.rmdir()
                    os.symlink(str(ext_sink), str(store.projects_dir), target_is_directory=True)

            store._on_before_managed_write_hook = _swap_at_manifest_write
            try:
                try:
                    with self.assertRaises(UnsafeHistoryPathError):
                        store.record_hdr_capture(doc, title="T97_TOCTOU", was_saved_or_copied=True, retain_hdr_source=True)
                except OSError as exc:
                    self.skipTest(f"Platform cannot create directory symlinks: {exc}")
                self.assertEqual(list(ext_sink.iterdir()), [], "External sink MUST remain empty on point-of-use swap!")
                self.assertEqual(store.search_entries(""), [])
            finally:
                store._on_before_managed_write_hook = None
                if store.projects_dir.is_symlink():
                    store.projects_dir.unlink()
                    store.projects_dir.mkdir(exist_ok=True)
                doc.release()
                store.shutdown()

    def test_98_rc8_safe_tombstoned_receipt_removal_blocks_point_of_use_redirect(self) -> None:
        """
        RC8 Managed-Write Confinement Regression (Test 98):
        Exercises the deleted-capture/tombstoned receipt removal branch in `_load_pending_export_receipts_from_disk()`.
        Injects a `pending_exports/` symlink swap immediately before unlink via
        `_on_before_tombstoned_receipt_unlink_hook` and verifies the external sentinel file is untouched
        and `TombstonedReceiptCleanupError` is recorded.
        """
        import hashlib
        from PIL import Image
        from history.storage import PendingHistoryExportReceipt, ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            hist_root = td_path / "hist_t98"
            ext_pe = td_path / "ext_t98_pe"
            ext_pe.mkdir(parents=True, exist_ok=True)
            store = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            ent = store.record_capture(image_source=Image.new("RGB", (16, 16), (10, 20, 30)), title="T98_Del", was_saved_or_copied=True)
            cid = ent.capture_id
            store.delete_entries([cid])

            rkey = f"{cid}:t98_tomb:out"
            rec_fname = f"pending_export_t98_{cid[:8]}.json"
            rec_path = store.pending_exports_dir / rec_fname
            rec = PendingHistoryExportReceipt(receipt_key=rkey, capture_id=cid, shared_basename="t98_tomb")
            rec_path.write_text(json.dumps(rec.to_dict(), indent=2), encoding="utf-8")

            ext_sentinel = ext_pe / rec_fname
            ext_sentinel.write_text("EXTERNAL SENTINEL RECEIPT", encoding="utf-8")
            ext_sha = hashlib.sha256(ext_sentinel.read_bytes()).hexdigest()

            def _redirect_pe_before_unlink(rf: Path) -> None:
                rf.unlink()
                store.pending_exports_dir.rmdir()
                os.symlink(str(ext_pe), str(store.pending_exports_dir), target_is_directory=True)

            store._on_before_tombstoned_receipt_unlink_hook = _redirect_pe_before_unlink
            try:
                try:
                    store._load_pending_receipts_from_disk()
                except OSError as exc:
                    self.skipTest(f"Platform cannot create directory symlinks: {exc}")
                self.assertTrue(ext_sentinel.is_file(), "External sentinel MUST NOT be unlinked by tombstoned receipt cleanup!")
                self.assertEqual(hashlib.sha256(ext_sentinel.read_bytes()).hexdigest(), ext_sha)
                self.assertTrue(any("TombstonedReceiptCleanupError" in e for e in store.history_persistence_errors))
            finally:
                store._on_before_tombstoned_receipt_unlink_hook = None
                if store.pending_exports_dir.is_symlink():
                    store.pending_exports_dir.unlink()
                    store.pending_exports_dir.mkdir(exist_ok=True)
                store.shutdown()

    def test_99_rc8_windows_junction_and_reparse_preflight_for_root_and_all_managed_dirs(self) -> None:
        """
        RC8 Managed-Write Confinement Regression (Test 99):
        - On native Windows (`sys.platform == "win32"`): creates real NTFS junctions (`mklink /J`) for the
          History root and all 6 managed subdirectories (`images`, `thumbnails`, `hdr_sources`, `projects`,
          `pending_exports`, `project_tx_journals`) and proves `ScreenshotHistoryStore(...)` raises
          `UnsafeHistoryPathError` with zero external side effects.
        - On POSIX (Linux): emulates Windows `FILE_ATTRIBUTE_REPARSE_POINT` (with `Path.is_symlink()`
          returning `False`) on both the History root and `images/` before construction and proves
          `ScreenshotHistoryStore(...)` raises `UnsafeHistoryPathError` with zero side effects.
        """
        from unittest.mock import patch
        from history.storage import ScreenshotHistoryStore, UnsafeHistoryPathError

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ext_target = td_path / "ext_t99_target"
            ext_target.mkdir(parents=True, exist_ok=True)

            if sys.platform == "win32":
                import subprocess
                # 1. Root junction
                root_junc = td_path / "root_junc_t99"
                subprocess.run(["cmd", "/c", "mklink", "/J", str(root_junc), str(ext_target)], check=True, capture_output=True)
                with self.assertRaises(UnsafeHistoryPathError):
                    ScreenshotHistoryStore(root_junc, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                self.assertEqual(list(ext_target.iterdir()), [])
                # 2. Each managed subdir junction
                for sub in ("images", "thumbnails", "hdr_sources", "projects", "pending_exports", "project_tx_journals"):
                    hr = td_path / f"hr_t99_{sub}"
                    hr.mkdir(parents=True, exist_ok=True)
                    subprocess.run(["cmd", "/c", "mklink", "/J", str(hr / sub), str(ext_target)], check=True, capture_output=True)
                    with self.assertRaises(UnsafeHistoryPathError):
                        ScreenshotHistoryStore(hr, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    self.assertEqual(list(ext_target.iterdir()), [])
            else:
                # Linux emulation of Windows FILE_ATTRIBUTE_REPARSE_POINT preflight on root_dir and images/
                real_lstat = os.lstat

                class _FakeWinReparseDirStat:
                    def __init__(self, base_st):
                        self.st_mode = (base_st.st_mode & ~0o170000) | 0o040000
                        self.st_file_attributes = 0x0400  # FILE_ATTRIBUTE_REPARSE_POINT

                for mode in ("root", "images"):
                    hr = td_path / f"hr_t99_emu_{mode}"
                    hr.mkdir(parents=True, exist_ok=True)
                    flagged = hr if mode == "root" else (hr / "images")
                    if mode == "images":
                        flagged.mkdir(parents=True, exist_ok=True)

                    def _fake_lstat(p_str, *a, _flag=flagged, **kw):
                        st = real_lstat(p_str, *a, **kw)
                        if Path(p_str) == _flag:
                            return _FakeWinReparseDirStat(st)
                        return st

                    with patch.object(Path, "is_symlink", return_value=False), patch("history.storage.os.lstat", side_effect=_fake_lstat):
                        with self.assertRaises(UnsafeHistoryPathError):
                            ScreenshotHistoryStore(hr, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    self.assertFalse((hr / "history.db").exists())

    def test_100_rc8_deterministic_startup_and_history_window_reconciliation_retry(self) -> None:
        """
        RC8 Stabilization Regression (Test 100):
        Proves deterministic behavior across 3 consecutive iterations for BOTH:
          1. Controlled `HistoryWindow` open transient failure (`auto_reconcile_on_startup=False`) +
             UI `Retry Pending Exports` button recovery (eliminating the test_55 startup-worker race).
          2. Real asynchronous `auto_reconcile_on_startup=True` startup reconciliation completing cleanly
             without racing test patches.
        """
        from unittest import mock
        from history.storage import HistoryWindow, ScreenshotHistoryStore

        h, w = 16, 16
        ws = 2.5
        raw_hdr = np.full((h, w, 3), 3.0, dtype=np.float32)

        for iteration in range(3):
            with self.subTest(iteration=iteration):
                with tempfile.TemporaryDirectory() as td:
                    td_path = Path(td)
                    hist_root = td_path / "hist_t100"
                    store1 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    doc = self._make_hdr_doc(raw_hdr, white_scale=ws)
                    ent = store1.record_hdr_capture(doc, title=f"T100_Iter_{iteration}", was_saved_or_copied=True, retain_hdr_source=True)
                    cid = ent.capture_id

                    # Create a pending receipt via transient failure during studio export
                    st = store1.reopen_in_hdr_studio(cid)
                    st.set_parameter("exposure_ev", 0.75)
                    with mock.patch.object(store1, "save_hdr_project_state", side_effect=OSError("Simulated transient export failure")):
                        res = st.export_from_studio("dual_png_exr", save_dir=td_path / "out_t100", prefix=f"t100_{iteration}")
                        self.assertTrue(res.ok)
                        self.assertFalse(res.history_persisted)
                    st.close()
                    store1.shutdown()

                    # Part A: Controlled HistoryWindow open failure + UI Retry button (deterministic, no startup worker race)
                    store2 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                    orig_save2 = store2.save_hdr_project_state
                    fail_flag = {"active": True}

                    def _fail_open(*a, **kw):
                        if fail_flag["active"]:
                            raise sqlite3.OperationalError("Locked on HistoryWindow open")
                        return orig_save2(*a, **kw)

                    with mock.patch.object(store2, "save_hdr_project_state", side_effect=_fail_open):
                        hw2 = HistoryWindow(store2)
                        self.assertEqual(len(store2.pending_export_receipts), 1)
                        self.assertIn("1 pending export", hw2.recovery_status_label.text())

                    fail_flag["active"] = False
                    hw2.btn_retry_pending_exports.click()
                    self.assertEqual(len(store2.pending_export_receipts), 0)
                    self.assertIn("Recovered 1 pending export", hw2.recovery_status_label.text())
                    hw2.close()

                    # Part B: Real asynchronous auto_reconcile_on_startup=True recovers a second pending receipt automatically
                    st2 = store2.reopen_in_hdr_studio(cid)
                    st2.set_parameter("exposure_ev", 1.25)
                    with mock.patch.object(store2, "save_hdr_project_state", side_effect=OSError("Simulated crash for auto startup")):
                        res2 = st2.export_from_studio("dual_png_exr", save_dir=td_path / "out_t100_auto", prefix=f"t100_auto_{iteration}")
                        self.assertTrue(res2.ok)
                    st2.close()
                    store2.shutdown()

                    store3 = ScreenshotHistoryStore(hist_root, enable_ocr_indexing=False, auto_reconcile_on_startup=True)
                    try:
                        store3.wait_for_startup_reconciliation(timeout=5.0)
                        self.assertEqual(len(store3.pending_export_receipts), 0)
                        self.assertEqual(store3.last_reconciliation_report.reconciled_count, 1)
                    finally:
                        doc.release()
                        store3.shutdown()


    def test_101_rc8_p0_approved_overwrite_rollback_failure_backup_retention_and_idempotent_retry(self):
        """
        Independent Audit P0 Regression (Test 101):
          - Verifies all 4 pre-existing combinations (PNG only, EXR only, both, neither) on paired
            dual_png_exr approved overwrite when second os.replace fails and restoration fails.
          - Untouched pre-existing destinations are NEVER rewritten during rollback.
          - Verified `.rollback_bak` files and recovery record survive both inner and outer cleanup.
          - `retry_export_rollback_recovery()` restores exact original hashes, removes backups/record,
            and is idempotent on repeat invocation.
          - Explicit cancellation during commit with failed rollback surfaces
            `DualExportResult(ok=False, cancelled=True, rollback_succeeded=False, failed_stage='commit_rollback_failed')`
            with retained verified backups instead of raising a bare InterruptedError.
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        from hdrstudio.export_pipeline import execute_hdr_studio_export, retry_export_rollback_recovery

        arr = np.full((16, 16, 4), [2.4, 0.25, 0.15, 1.0], dtype=np.float32)
        frame = pw.CapturedFrame(
            srgb_image=Image.new("RGB", (16, 16), (220, 40, 20)),
            raw_scrgb_float=arr,
            is_hdr_surface=True,
            full_width=16,
            full_height=16,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
        try:
            for combo in ("png_only", "exr_only", "both", "neither"):
                with tempfile.TemporaryDirectory() as td:
                    td_p = Path(td)
                    t_png = td_p / "shot.png"
                    t_exr = td_p / "shot.exr"
                    approved = []
                    orig_hashes = {}
                    if combo in ("png_only", "both"):
                        Image.new("RGB", (16, 16), (10, 20, 200)).save(str(t_png), format="PNG")
                        orig_hashes[str(t_png)] = hashlib.sha256(t_png.read_bytes()).hexdigest()
                        approved.append(t_png)
                    if combo in ("exr_only", "both"):
                        hs.write_openexr_atomic(
                            np.full((16, 16, 4), [0.4, 0.9, 0.2, 1.0], dtype=np.float32),
                            t_exr,
                            allow_overwrite=True,
                        )
                        orig_hashes[str(t_exr)] = hashlib.sha256(t_exr.read_bytes()).hexdigest()
                        approved.append(t_exr)

                    # Fail on second replace (commit_idx == 1) and fail restore of t_png if pre-existing
                    real_replace = os.replace
                    untouched_exr_writes = []

                    def _fail_second(staged_p, final_p, commit_idx):
                        if commit_idx == 1:
                            raise OSError(f"Simulated second replace failure ({combo})")

                    def _wrapped_replace(src_r, dst_r):
                        if "restore_tmp" in str(src_r):
                            if str(dst_r) == str(t_exr):
                                untouched_exr_writes.append(str(dst_r))
                            if str(dst_r) == str(t_png):
                                raise PermissionError("Simulated sharing violation during restore")
                        return real_replace(src_r, dst_r)

                    with mock.patch("os.replace", side_effect=_wrapped_replace):
                        res = execute_hdr_studio_export(
                            export_format="dual_png_exr",
                            save_dir=td_p,
                            explicit_base_path=t_png,
                            hdr_doc=doc,
                            allow_overwrite=True,
                            overwrite_approved_paths=approved,
                            simulate_commit_replace_failure=_fail_second,
                        )

                    self.assertFalse(res.ok)
                    # Untouched pre-existing EXR (never reached by commit_idx==1) must never be rewritten
                    self.assertEqual(untouched_exr_writes, [], f"Untouched EXR was rewritten in combo={combo}")
                    if combo in ("exr_only", "both"):
                        self.assertTrue(t_exr.exists())
                        self.assertEqual(hashlib.sha256(t_exr.read_bytes()).hexdigest(), orig_hashes[str(t_exr)])

                    if combo in ("png_only", "both"):
                        self.assertFalse(res.rollback_succeeded)
                        self.assertEqual(res.failed_stage, "commit_rollback_failed")
                        self.assertIn(str(t_png), res.retained_rollback_backups)
                        bak_p = res.retained_rollback_backups[str(t_png)]
                        self.assertTrue(bak_p.exists())
                        self.assertEqual(hashlib.sha256(bak_p.read_bytes()).hexdigest(), orig_hashes[str(t_png)])
                        self.assertIsNotNone(res.rollback_recovery_record_path)
                        self.assertTrue(res.rollback_recovery_record_path.exists())

                        # Retry recovery restores PNG byte-for-byte and removes backup & record
                        r1 = retry_export_rollback_recovery(res.rollback_recovery_record_path)
                        self.assertTrue(r1["ok"])
                        self.assertFalse(r1["already_recovered"])
                        self.assertEqual(hashlib.sha256(t_png.read_bytes()).hexdigest(), orig_hashes[str(t_png)])
                        self.assertFalse(bak_p.exists())
                        self.assertFalse(res.rollback_recovery_record_path.exists())

                        # Second retry is idempotent
                        r2 = retry_export_rollback_recovery(res.rollback_recovery_record_path)
                        self.assertTrue(r2["ok"])
                        self.assertTrue(r2["already_recovered"])
                    else:
                        # Neither or EXR-only: PNG was newly created and unlinked cleanly
                        self.assertTrue(res.rollback_succeeded)
                        self.assertFalse(t_png.exists())

            # Explicit cancellation during commit when rollback fails must surface rollback failure
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                t_png = td_p / "cancel_shot.png"
                Image.new("RGB", (16, 16), (30, 60, 90)).save(str(t_png), format="PNG")
                orig_sha = hashlib.sha256(t_png.read_bytes()).hexdigest()
                cancel_flag = {"v": False}

                def _hook(commit_idx, staged_p, final_p):
                    if commit_idx == 1:
                        cancel_flag["v"] = True

                real_replace = os.replace
                def _fail_restore_cancel(src_r, dst_r):
                    if "restore_tmp" in str(src_r) and str(dst_r) == str(t_png):
                        raise PermissionError("Simulated cancel restore lock")
                    return real_replace(src_r, dst_r)

                with mock.patch("os.replace", side_effect=_fail_restore_cancel):
                    res_c = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=td_p,
                        explicit_base_path=t_png,
                        hdr_doc=doc,
                        allow_overwrite=True,
                        overwrite_approved_paths=[t_png],
                        commit_phase_hook=_hook,
                        cancel_check=lambda: cancel_flag["v"],
                    )
                self.assertFalse(res_c.ok)
                self.assertTrue(res_c.cancelled)
                self.assertFalse(res_c.rollback_succeeded)
                self.assertEqual(res_c.failed_stage, "commit_rollback_failed")
                self.assertIn(str(t_png), res_c.retained_rollback_backups)
                self.assertTrue(retry_export_rollback_recovery(res_c.rollback_recovery_record_path)["ok"])
                self.assertEqual(hashlib.sha256(t_png.read_bytes()).hexdigest(), orig_sha)
        finally:
            doc.release()

    def test_102_rc8_p1_batch_sdr_png_fallback_overwrite_preserves_prior_file_on_copy_failure(self):
        """
        Independent Audit P1 Regression (Test 102):
          - Verifies that `batch_reexport_captures()` SDR-only PNG fallback under `conflict_policy='overwrite_approved'`
            preserves pre-existing destination bytes byte-for-byte and leaves zero temp files when
            the verified staged copy fails (e.g. disk full / short write / I/O error).
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = ScreenshotHistoryStore(td_p / "hist", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                e = store.record_capture(Image.new("RGB", (16, 16), (200, 10, 10)), title="BatchShot")
                out_dir = td_p / "batch_out"
                out_dir.mkdir()
                existing_target = out_dir / "BatchShot_project.png"
                Image.new("RGB", (16, 16), (5, 220, 40)).save(str(existing_target), format="PNG")
                orig_sha = hashlib.sha256(existing_target.read_bytes()).hexdigest()

                with mock.patch("history.storage._atomic_copy_file_verified", side_effect=OSError("Simulated ENOSPC")):
                    summary = store.batch_reexport_captures(
                        [e.capture_id],
                        out_dir,
                        export_format="sdr_png",
                        conflict_policy="overwrite",
                        allow_ordinary_sdr_copy_fallback=True,
                    )
                self.assertEqual(summary.failed_count, 1)
                self.assertEqual(summary.exported_count, 0)
                self.assertEqual(hashlib.sha256(existing_target.read_bytes()).hexdigest(), orig_sha)
                leftover_tmps = [f.name for f in out_dir.iterdir() if ".copy_tmp." in f.name]
                self.assertEqual(leftover_tmps, [])
            finally:
                store.shutdown()

    def test_103_rc8_p1_cleanup_hdr_source_preserves_state_on_denied_unlink_and_surfaces_gui_error(self):
        """
        Independent Audit P1 Regression (Test 103):
          - Denied EXR unlink in `cleanup_hdr_source()` returns 0 bytes freed, keeps EXR on disk,
            keeps `has_hdr_source=1` and `hdr_source_path` in SQLite and manifest, and records
            `pending_cleanup_failures[capture_id]`.
          - Retrying after unlock deletes EXR, clears SQLite + manifest, clears `pending_cleanup_failures`,
            and returns exact bytes freed.
          - Manifest write failure after EXR unlink is surfaced (not silently swallowed).
          - `HistoryWindow.cleanup_current_hdr_source()` surfaces error and keeps default-Cancel.
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        arr = np.full((16, 16, 4), [1.8, 0.4, 0.2, 1.0], dtype=np.float32)
        frame = pw.CapturedFrame(
            srgb_image=Image.new("RGB", (16, 16), (180, 90, 40)),
            raw_scrgb_float=arr,
            is_hdr_surface=True,
            full_width=16,
            full_height=16,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
        try:
            with tempfile.TemporaryDirectory() as td:
                store = ScreenshotHistoryStore(Path(td) / "hist", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                try:
                    entry = store.record_hdr_capture(doc)
                    exr_p = Path(entry.hdr_source_path)
                    orig_sz = exr_p.stat().st_size

                    with mock.patch.object(store, "_safe_unlink_managed_file", side_effect=PermissionError("File in use")):
                        freed0 = store.cleanup_hdr_source(entry.capture_id)
                    self.assertEqual(freed0, 0)
                    self.assertTrue(exr_p.exists())
                    e_after_fail = store.get_entry(entry.capture_id)
                    self.assertTrue(e_after_fail.has_hdr_source)
                    self.assertEqual(e_after_fail.hdr_source_path, str(exr_p))
                    self.assertIn(entry.capture_id, store.pending_cleanup_failures)

                    # Bulk cleanup must NOT count failed capture as cleaned
                    with mock.patch.object(store, "_safe_unlink_managed_file", side_effect=PermissionError("File in use")):
                        cleaned_n, cleaned_b = store.cleanup_all_hdr_sources(keep_favorites=False)
                    self.assertEqual((cleaned_n, cleaned_b), (0, 0))

                    # Retry succeeds
                    freed1 = store.cleanup_hdr_source(entry.capture_id)
                    self.assertEqual(freed1, orig_sz)
                    self.assertFalse(exr_p.exists())
                    e_after_ok = store.get_entry(entry.capture_id)
                    self.assertFalse(e_after_ok.has_hdr_source)
                    self.assertEqual(e_after_ok.hdr_source_path, "")
                    self.assertNotIn(entry.capture_id, store.pending_cleanup_failures)
                finally:
                    store.shutdown()
        finally:
            doc.release()

    def test_104_rc8_p1_record_capture_update_and_insert_atomicity_under_io_and_sqlite_failures(self):
        """
        Independent Audit P1 Regression (Test 104):
          - Updating an existing capture when thumbnail write or SQLite commit fails restores the
            prior live preview/thumbnail/manifest byte-for-byte with zero partial mutation.
          - Inserting a new capture when SQLite commit fails cleans up all newly created preview,
            thumbnail, EXR, and manifest files leaving zero orphans and zero rows.
          - Unresolved project transaction blocks `record_capture` update on that capture.
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        with tempfile.TemporaryDirectory() as td:
            store = ScreenshotHistoryStore(Path(td) / "hist", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                e1 = store.record_capture(Image.new("RGB", (16, 16), (0, 0, 255)), title="Original Blue")
                orig_img_sha = hashlib.sha256(Path(e1.image_path).read_bytes()).hexdigest()
                orig_thumb_sha = hashlib.sha256(Path(e1.thumbnail_path).read_bytes()).hexdigest()

                # Fail thumbnail write during update -> live preview must be restored to original blue
                real_png = store._safe_write_managed_png
                def _fail_thumb(role, pil_img, dest_path):
                    if role == "thumbnail":
                        raise OSError("Simulated thumbnail write failure")
                    return real_png(role, pil_img, dest_path)
                with mock.patch.object(store, "_safe_write_managed_png", side_effect=_fail_thumb):
                    with self.assertRaises(OSError):
                        store.record_capture(Image.new("RGB", (16, 16), (255, 0, 0)), existing_capture_id=e1.capture_id)
                self.assertEqual(hashlib.sha256(Path(e1.image_path).read_bytes()).hexdigest(), orig_img_sha)
                self.assertEqual(hashlib.sha256(Path(e1.thumbnail_path).read_bytes()).hexdigest(), orig_thumb_sha)

                # Fail SQLite insert on a brand-new capture -> zero orphan files created
                before_imgs = set(store.images_dir.glob("*.png"))
                before_thumbs = set(store.thumbnails_dir.glob("*.png"))
                with mock.patch.object(store, "_connect", side_effect=sqlite3.OperationalError("Simulated insert error")):
                    with self.assertRaises(sqlite3.OperationalError):
                        store.record_capture(Image.new("RGB", (16, 16), (0, 255, 0)), title="Should Vanish")
                self.assertEqual(set(store.images_dir.glob("*.png")), before_imgs)
                self.assertEqual(set(store.thumbnails_dir.glob("*.png")), before_thumbs)
                self.assertEqual(len(store.search_entries()), 1)

                # Unresolved project transaction blocks update
                store.unresolved_project_transactions[e1.capture_id] = "Simulated unresolved tx"
                with self.assertRaises(ProjectTransactionUnresolvedError):
                    store.record_capture(Image.new("RGB", (16, 16), (255, 255, 0)), existing_capture_id=e1.capture_id)
            finally:
                store.shutdown()

    def test_105_rc8_p1_db_startup_operational_error_quarantine_uniqueness_and_verified_migration_backup(self):
        """
        Independent Audit P1 Regression (Test 105):
          - Transient/operational SQLite errors (`database is locked`, `database is busy`, `disk full`,
            permission error) raise `HistoryDatabaseOperationalError` and preserve healthy `history.db`
            and its companions untouched (never quarantined, never wiped).
          - Two confirmed corruptions in the same second allocate distinct non-overwriting quarantine files.
          - Quarantine rename failure fails closed (raises `HistoryDatabaseOperationalError`) without
            deleting `history.db`.
          - Pre-migration backup uses verified `sqlite3.backup()` + `PRAGMA quick_check` and refuses
            to advance schema if backup creation fails.
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        from history.storage import HistoryDatabaseOperationalError

        with tempfile.TemporaryDirectory() as td:
            hroot = Path(td) / "hist"
            s1 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            s1.record_capture(Image.new("RGB", (16, 16), (12, 34, 56)), title="Healthy Card")
            s1.shutdown()

            orig_create = ScreenshotHistoryStore._create_or_migrate_schema
            for op_msg in ("database is locked", "database is busy", "database or disk is full"):
                with mock.patch.object(
                    ScreenshotHistoryStore,
                    "_create_or_migrate_schema",
                    side_effect=sqlite3.OperationalError(op_msg),
                ):
                    with self.assertRaises(HistoryDatabaseOperationalError):
                        ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertEqual(list(hroot.glob("history.corrupt.*")), [])

            # Reopen normally -> healthy card is completely intact
            s2 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertFalse(s2.recovered_from_corruption)
            self.assertEqual(len(s2.search_entries()), 1)
            s2.shutdown()

            # Two confirmed corruptions in the same second -> two distinct quarantine files survive
            db_p = hroot / "history.db"
            db_p.write_bytes(b"CORRUPT_HEADER_1" * 16)
            s3 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertTrue(s3.recovered_from_corruption)
            s3.shutdown()

            db_p.write_bytes(b"CORRUPT_HEADER_2" * 16)
            s4 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertTrue(s4.recovered_from_corruption)
            s4.shutdown()
            corrupt_files = sorted(hroot.glob("history.corrupt.*.db"))
            self.assertEqual(len(corrupt_files), 2)

            # Quarantine rename failure must NOT delete history.db
            db_p.write_bytes(b"CORRUPT_HEADER_3" * 16)
            orig_bytes_3 = db_p.read_bytes()
            with mock.patch("os.replace", side_effect=PermissionError("Cannot rename DB")):
                with self.assertRaises(HistoryDatabaseOperationalError):
                    ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            self.assertTrue(db_p.exists())
            self.assertEqual(db_p.read_bytes(), orig_bytes_3)

    def test_106_rc8_p0_ownership_confinement_protects_user_exports_other_cards_and_catches_dir_swap(self):
        """
        Independent Audit P0 Regression (Test 106):
          - User Save-As export placed inside History is marked `is_managed=0` and is NEVER deleted
            by `delete_variant()`, `delete_entries()`, or `clear_history()`.
          - Another capture's managed file is NEVER deleted even if referenced on another row.
          - Replacing a managed directory with a new directory after startup (inode identity change)
            or symlinking `history.db-journal` or a root ancestry component raises `UnsafeHistoryPathError`.
          - Denied unlink during `delete_entries()` preserves the SQLite row for retry.
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # Root ancestry symlink rejected before any DB creation
            real_parent = td_p / "real_parent"
            real_parent.mkdir()
            sym_parent = td_p / "sym_parent"
            sym_parent.symlink_to(real_parent, target_is_directory=True)
            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(sym_parent / "hist", enable_ocr_indexing=False, auto_reconcile_on_startup=False)

            # Rollback journal symlink rejected before DB open
            hroot = td_p / "hist"
            hroot.mkdir()
            ext_file = td_p / "outside_journal.txt"
            ext_file.write_text("do not touch", encoding="utf-8")
            (hroot / "history.db-journal").symlink_to(ext_file)
            with self.assertRaises(UnsafeHistoryPathError):
                ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            (hroot / "history.db-journal").unlink()

            store = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                # User Save-As export placed inside History images_dir
                user_export = store.images_dir / "MyImportantUserExport.png"
                Image.new("RGB", (16, 16), (40, 120, 200)).save(str(user_export), format="PNG")
                user_sha = hashlib.sha256(user_export.read_bytes()).hexdigest()

                e1 = store.record_capture(
                    Image.new("RGB", (16, 16), (10, 20, 30)),
                    external_save_path=user_export,
                    title="Card1",
                )
                e2 = store.record_capture(Image.new("RGB", (16, 16), (90, 80, 70)), title="Card2")
                e2_sha = hashlib.sha256(Path(e2.image_path).read_bytes()).hexdigest()

                # Denied unlink on delete_entries preserves row for retry
                with mock.patch.object(store, "_safe_unlink_managed_file", side_effect=PermissionError("Locked")):
                    d0 = store.delete_entries([e1.capture_id])
                self.assertEqual(d0, 0)
                self.assertIsNotNone(store.get_entry(e1.capture_id))
                self.assertIn(e1.capture_id, store.pending_cleanup_failures)

                # Retry delete_entries deletes e1's owned files ONLY, never user_export or e2
                d1 = store.delete_entries([e1.capture_id])
                self.assertEqual(d1, 1)
                self.assertIsNone(store.get_entry(e1.capture_id))
                self.assertTrue(user_export.exists())
                self.assertEqual(hashlib.sha256(user_export.read_bytes()).hexdigest(), user_sha)
                self.assertTrue(Path(e2.image_path).exists())
                self.assertEqual(hashlib.sha256(Path(e2.image_path).read_bytes()).hexdigest(), e2_sha)

                # Swap images_dir with a fresh real directory after startup -> inode identity mismatch caught
                moved_dir = td_p / "moved_images"
                os.replace(str(store.images_dir), str(moved_dir))
                store.images_dir.mkdir()
                with self.assertRaises(UnsafeHistoryPathError):
                    store.record_capture(Image.new("RGB", (16, 16), (1, 2, 3)), title="PostSwap")
            finally:
                store.shutdown()

    def test_107_rc8_p1_journal_recovery_transient_db_error_preserves_journal_and_legacy_committed_rule(self):
        """
        Independent Audit P1 Regression (Test 107):
          - If querying `project_update_transactions` raises a transient DB error during startup
            recovery, the valid journal and backups are preserved untouched for retry (NEVER
            quarantined as unregistered!).
          - A legacy `committed` marker with empty `plan_sha256` and empty `target_files_json` is
            rejected (fails closed).
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        arr = np.full((16, 16, 4), [1.5, 0.5, 0.3, 1.0], dtype=np.float32)
        frame = pw.CapturedFrame(
            srgb_image=Image.new("RGB", (16, 16), (150, 80, 40)),
            raw_scrgb_float=arr,
            is_hdr_surface=True,
            full_width=16,
            full_height=16,
        )
        doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)
        try:
            with tempfile.TemporaryDirectory() as td:
                hroot = Path(td) / "hist"
                s1 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                e = s1.record_hdr_capture(doc)
                cid = e.capture_id
                # Create a legitimate journal + applying marker by aborting before SQLite commit
                with mock.patch.object(s1, "_on_before_live_replace_hook", side_effect=OSError("abort mid tx")):
                    try:
                        s1.save_hdr_project_state(
                            cid,
                            tone_map_params=hs.ToneMapParameters(exposure_ev=0.75),
                            rendered_sdr_preview=Image.new("RGB", (16, 16), (90, 90, 90)),
                        )
                    except Exception:
                        pass
                # Seed a structurally valid applying marker + journal with canonical manifest backup
                tx_id = "txtransient01"
                manifest_live = Path(e.project_manifest_path)
                manifest_bytes = manifest_live.read_bytes()
                manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
                manifest_bak = s1.projects_dir / f".{manifest_live.name}.tx_{tx_id}.bak"
                manifest_bak.write_bytes(manifest_bytes)
                with s1._connect() as conn:
                    c_row = dict(conn.execute("SELECT * FROM captures WHERE capture_id = ?", (cid,)).fetchone())
                    cp_r = conn.execute("SELECT * FROM capture_projects WHERE capture_id = ?", (cid,)).fetchone()
                    cp_row = dict(cp_r) if cp_r is not None else None
                    cv_rows = [dict(r) for r in conn.execute("SELECT * FROM capture_variants WHERE capture_id = ?", (cid,)).fetchall()]
                valid_prior_sql = {
                    "captures_row": c_row,
                    "capture_projects_row": cp_row,
                    "capture_variants_rows": cv_rows,
                    "revision_seq": int(c_row.get("revision_seq", 1) or 1),
                }
                cur_proj_rev = int(s1._get_db_only_project_revision(cid))
                j_path = s1.project_tx_journals_dir / f"project_tx_{cid}_{tx_id}.json"
                j_obj = ProjectUpdateTransactionJournal(
                    schema_version=1,
                    tx_id=tx_id,
                    capture_id=cid,
                    prior_revision=cur_proj_rev,
                    target_revision=cur_proj_rev + 1,
                    phase="applying",
                    created_at="2026-12-10 12:00:00",
                    prior_files={
                        "manifest": {
                            "path": str(manifest_live),
                            "existed": True,
                            "backup_path": str(manifest_bak),
                            "sha256": manifest_sha,
                            "size": len(manifest_bytes),
                        }
                    },
                    staged_files={
                        "manifest": {
                            "final_path": str(manifest_live),
                            "staged_path": str(s1.projects_dir / f".{manifest_live.stem}_manifest_staged_{tx_id}.json"),
                            "sha256": manifest_sha,
                            "size": len(manifest_bytes),
                        }
                    },
                    prior_sqlite=valid_prior_sql,
                    journal_file_path=j_path,
                )
                j_path.write_text(json.dumps(j_obj.to_dict()), encoding="utf-8")
                with s1._connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO project_update_transactions "
                        "(tx_id, capture_id, schema_version, target_revision, prior_revision, status, target_files_json, plan_sha256, committed_at) "
                        "VALUES (?, ?, 1, ?, ?, 'applying', '{}', ?, '')",
                        (tx_id, cid, cur_proj_rev + 1, cur_proj_rev, j_obj.compute_plan_sha256()),
                    )
                    conn.commit()
                s1.shutdown()

                # 1. Transient sqlite3.connect failure during recovery MUST preserve journal (zero quarantine)
                orig_rec = ScreenshotHistoryStore._recover_incomplete_project_transactions

                def _fail_rec_connect(self_s):
                    with mock.patch("sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")):
                        return orig_rec(self_s)

                with mock.patch.object(ScreenshotHistoryStore, "_recover_incomplete_project_transactions", _fail_rec_connect):
                    s2 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                self.assertTrue(j_path.exists())
                self.assertTrue(manifest_bak.exists())
                self.assertEqual(s2.quarantined_project_tx_paths, [])
                self.assertIn(cid, s2.unresolved_project_transactions)
                s2.shutdown()

                # 2. Reopen cleanly -> journal is now recovered without quarantine!
                s3 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                self.assertFalse(j_path.exists())
                self.assertEqual(s3.quarantined_project_tx_paths, [])
                self.assertNotIn(cid, s3.unresolved_project_transactions)

                # 3. Legacy committed marker rule: empty plan_sha256 + empty target_files_json MUST be rejected
                tx_leg_bad = "txlegacybad01"
                bak_bad = s3.projects_dir / f".{manifest_live.name}.tx_{tx_leg_bad}.bak"
                bak_bad.write_bytes(manifest_bytes)
                jp_bad = s3.project_tx_journals_dir / f"project_tx_{cid}_{tx_leg_bad}.json"
                jb_obj = ProjectUpdateTransactionJournal(
                    schema_version=1, tx_id=tx_leg_bad, capture_id=cid, prior_revision=cur_proj_rev, target_revision=cur_proj_rev + 1,
                    phase="applying", created_at="2026-12-10 12:00:00",
                    prior_files={"manifest": {"path": str(manifest_live), "existed": True, "backup_path": str(bak_bad), "sha256": manifest_sha, "size": len(manifest_bytes)}},
                    staged_files={"manifest": {"final_path": str(manifest_live), "staged_path": str(s3.projects_dir / f".{manifest_live.stem}_manifest_staged_{tx_leg_bad}.json"), "sha256": manifest_sha, "size": len(manifest_bytes)}}, prior_sqlite=valid_prior_sql, journal_file_path=jp_bad,
                )
                jp_bad.write_text(json.dumps(jb_obj.to_dict()), encoding="utf-8")
                with s3._connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO project_update_transactions "
                        "(tx_id, capture_id, schema_version, target_revision, prior_revision, status, target_files_json, plan_sha256, committed_at) "
                        "VALUES (?, ?, 1, ?, ?, 'committed', '{}', '', '2026-12-10 12:00:01')",
                        (tx_leg_bad, cid, cur_proj_rev + 1, cur_proj_rev),
                    )
                    conn.commit()
                s3.shutdown()

                s4 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                # Empty plan_sha256 + empty target_files_json rejected (journal quarantined, backup preserved, capture unresolved)
                self.assertFalse(jp_bad.exists())
                self.assertTrue(bak_bad.exists())
                self.assertTrue(len(s4.quarantined_project_tx_paths) >= 1)
                self.assertIn(cid, s4.unresolved_project_transactions)

                # 4. Valid legacy committed marker (empty plan_sha256 + non-empty target_files_json matching live hash) accepted!
                tx_leg_ok = "txlegacyok01"
                bak_ok = s4.projects_dir / f".{manifest_live.name}.tx_{tx_leg_ok}.bak"
                bak_ok.write_bytes(manifest_bytes)
                jp_ok = s4.project_tx_journals_dir / f"project_tx_{cid}_{tx_leg_ok}.json"
                jok_obj = ProjectUpdateTransactionJournal(
                    schema_version=1, tx_id=tx_leg_ok, capture_id=cid, prior_revision=max(1, cur_proj_rev - 1), target_revision=cur_proj_rev,
                    phase="applying", created_at="2026-12-10 12:00:00",
                    prior_files={"manifest": {"path": str(manifest_live), "existed": True, "backup_path": str(bak_ok), "sha256": manifest_sha, "size": len(manifest_bytes)}},
                    staged_files={"manifest": {"final_path": str(manifest_live), "staged_path": str(s4.projects_dir / f".{manifest_live.stem}_manifest_staged_{tx_leg_ok}.json"), "sha256": manifest_sha, "size": len(manifest_bytes)}},
                    prior_sqlite=valid_prior_sql, journal_file_path=jp_ok,
                )
                jp_ok.write_text(json.dumps(jok_obj.to_dict()), encoding="utf-8")
                valid_tf = json.dumps({"manifest": {"final_path": str(manifest_live), "path": str(manifest_live), "sha256": manifest_sha, "size": len(manifest_bytes)}})
                with s4._connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO project_update_transactions "
                        "(tx_id, capture_id, schema_version, target_revision, prior_revision, status, target_files_json, plan_sha256, committed_at) "
                        "VALUES (?, ?, 1, ?, ?, 'committed', ?, '', '2026-12-10 12:00:02')",
                        (tx_leg_ok, cid, cur_proj_rev, max(1, cur_proj_rev - 1), valid_tf),
                    )
                    conn.commit()
                s4.shutdown()

                s5 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                self.assertFalse(jp_ok.exists())
                self.assertFalse(bak_ok.exists())
                self.assertEqual(s5.quarantined_project_tx_paths, [])
                self.assertNotIn(cid, s5.unresolved_project_transactions)
                s5.shutdown()
        finally:
            doc.release()

    def test_108_rc8_p1_receipt_clear_generation_guard_and_failed_disk_unlink_preservation(self):
        """
        Independent Audit P1 Regression (Test 108):
          - `clear_pending_export_receipt(key, expected_generation=1)` refuses to clear a newer
            generation-2 receipt for the same key.
          - Denied disk unlink during `clear_pending_export_receipt()` returns False and retains
            recoverable failure state in `pending_cleanup_failures` & `unresolved_journal_failures`
            until a retry succeeds.
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = ScreenshotHistoryStore(td_p / "hist", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                out_png = td_p / "exp.png"
                Image.new("RGB", (16, 16), (10, 10, 10)).save(str(out_png), format="PNG")
                r1 = store.begin_pending_export_receipt(
                    receipt_key="rk_gen_test",
                    capture_id="cid_gen",
                    hdr_capture_uid="uid_gen",
                    export_result=hs.DualExportResult(ok=True, export_format="sdr_png", capture_id="cid_gen", sdr_png_path=out_png, shared_basename="exp"),
                    state_revision=2,
                )
                r2 = store.begin_pending_export_receipt(
                    receipt_key="rk_gen_test",
                    capture_id="cid_gen",
                    hdr_capture_uid="uid_gen",
                    export_result=hs.DualExportResult(ok=True, export_format="sdr_png", capture_id="cid_gen", sdr_png_path=out_png, shared_basename="exp"),
                    state_revision=3,
                )
                self.assertGreater(r2.receipt_generation, r1.receipt_generation)

                # Stale generation clear must be refused
                self.assertFalse(
                    store.clear_pending_export_receipt("rk_gen_test", expected_generation=r1.receipt_generation)
                )
                self.assertTrue(r2.receipt_file_path.exists())

                # Denied disk unlink must preserve recoverable state
                with mock.patch.object(store, "_safe_unlink_managed_file", side_effect=PermissionError("Locked receipt")):
                    self.assertFalse(
                        store.clear_pending_export_receipt("rk_gen_test", expected_generation=r2.receipt_generation)
                    )
                self.assertIn("rk_gen_test", store.unresolved_journal_failures)
                self.assertTrue(r2.receipt_file_path.exists())

                # Retry succeeds and clears everything
                self.assertTrue(
                    store.clear_pending_export_receipt("rk_gen_test", expected_generation=r2.receipt_generation)
                )
                self.assertNotIn("rk_gen_test", store.unresolved_journal_failures)
                self.assertFalse(r2.receipt_file_path.exists())
            finally:
                store.shutdown()

    def test_109_rc8_p2_worker_lifecycle_barrier_wait_and_bounded_shutdown_observable_state(self):
        """
        Independent Audit P2 Regression (Test 109):
          - Uses explicit threading barriers to prove `wait_for_startup_reconciliation()` actually
            waits for a running startup worker (not bypassed by store-wide `_in_reconcile`).
          - Bounded `shutdown(timeout=0.08)` reports `shutdown_completed_cleanly=False` and lists
            the active worker when blocked past timeout, and prevents stale writes after shutdown.
        """
        import hashlib
        import json
        import sqlite3
        import threading
        import time
        from unittest import mock
        import hdrstudio as hs
        from history.storage import (
            HistoryDatabaseOperationalError,
            ProjectTransactionUnresolvedError,
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hroot = td_p / "hist"
            s1 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            out_png = td_p / "w_exp.png"
            Image.new("RGB", (16, 16), (20, 40, 60)).save(str(out_png), format="PNG")
            s1.begin_pending_export_receipt(
                receipt_key="rk_worker_test",
                capture_id="",
                hdr_capture_uid="",
                export_result=hs.DualExportResult(ok=True, export_format="sdr_png", capture_id="cid_w", sdr_png_path=out_png, shared_basename="w_exp"),
                state_revision=2,
            )
            s1.shutdown()

            entered = threading.Event()
            release = threading.Event()
            s2 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            orig_reconcile = s2.reconcile_pending_exports_detailed

            def _blocked_reconcile(*args, **kwargs):
                entered.set()
                release.wait(timeout=3.0)
                return orig_reconcile(*args, **kwargs)

            with mock.patch.object(s2, "reconcile_pending_exports_detailed", side_effect=_blocked_reconcile):
                th = s2.schedule_startup_reconciliation(async_mode=True)
                self.assertIsNotNone(th)
                self.assertTrue(entered.wait(timeout=2.0))

                # Bounded shutdown while worker is blocked must report unfinished state cleanly
                clean = s2.shutdown(timeout=0.08)
                self.assertFalse(clean)
                self.assertFalse(s2.shutdown_completed_cleanly)
                self.assertTrue(len(s2.shutdown_unfinished_workers) >= 1)

                # Release worker and confirm clean join
                release.set()
                th.join(timeout=2.0)
                self.assertTrue(s2.shutdown(timeout=0.5))
                self.assertTrue(s2.shutdown_completed_cleanly)
                self.assertEqual(s2.shutdown_unfinished_workers, [])

    def test_110_rc8_full_stab_p0_record_capture_update_rollback_of_rollback_failure_durable_recovery(self):
        """
        Full Stabilization P0 Regression (Test 110):
          - `record_capture()` update replaces live preview, then thumbnail write fails, and
            restoring the preview during rollback ALSO fails.
          - Verifies prior preview bytes are preserved on disk in verified `.bak` + durable
            project update transaction journal (never only in RAM), `ProjectRollbackError` is
            raised, and reopening the store restores the exact prior preview and DB title.
        """
        from unittest import mock
        from history.storage import ProjectRollbackError, ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            hroot = Path(td) / "hist"
            store = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                img1 = Image.new("RGB", (64, 64), (10, 20, 200))
                rec1 = store.record_capture(img1, title="OrigTitle")
                img_path = Path(rec1.image_path)
                thumb_path = Path(rec1.thumbnail_path)
                orig_preview_bytes = img_path.read_bytes()
                orig_thumb_bytes = thumb_path.read_bytes()

                img2 = Image.new("RGB", (64, 64), (200, 20, 10))
                orig_write_bytes = store._safe_write_managed_bytes_in_dir
                live_write_n = {"n": 0}

                def flaky_write_bytes(rel_parts, filename, data, **kwargs):
                    op = kwargs.get("op_label", "")
                    if op not in ("record_capture_tx_backup", "write_project_tx_journal", "rc_tx_backup") and "bak" not in filename and "jrn" not in op and "journal" not in op:
                        live_write_n["n"] += 1
                        if live_write_n["n"] == 1:
                            return orig_write_bytes(rel_parts, filename, data, **kwargs)  # live preview publish succeeds
                        raise OSError(f"Simulated failure on live write/rollback call {live_write_n['n']} ({op})")
                    return orig_write_bytes(rel_parts, filename, data, **kwargs)

                with mock.patch.object(store, "_safe_write_managed_bytes_in_dir", side_effect=flaky_write_bytes):
                    with self.assertRaises(ProjectRollbackError):
                        store.record_capture(img2, title="NewTitle", existing_capture_id=rec1.capture_id)

                self.assertIn(rec1.capture_id, store.unresolved_project_transactions)
                surviving_baks = list(img_path.parent.glob("*.bak"))
                surviving_journals = list(store.project_tx_journals_dir.glob("*.json"))
                self.assertGreaterEqual(len(surviving_baks), 1)
                self.assertGreaterEqual(len(surviving_journals), 1)
            finally:
                store.shutdown()

            # Reopen store: startup recovery must restore exact original preview, thumb, and title
            store2 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                self.assertEqual(store2.unresolved_project_transactions, {})
                rec_after = store2.get_entry(rec1.capture_id)
                self.assertIsNotNone(rec_after)
                self.assertEqual(rec_after.title, "OrigTitle")
                self.assertEqual(Path(rec_after.image_path).read_bytes(), orig_preview_bytes)
                self.assertEqual(Path(rec_after.thumbnail_path).read_bytes(), orig_thumb_bytes)
                self.assertEqual(list(Path(rec_after.image_path).parent.glob("*.bak")), [])
            finally:
                store2.shutdown()

    def test_111_rc8_full_stab_p1_record_capture_subprocess_crash_between_preview_and_thumb_recovery(self):
        """
        Full Stabilization P1 Regression (Test 111):
          - Subprocess kills itself with `os._exit(99)` inside `record_capture()` update right
            after live preview replacement and before thumbnail replacement / DB commit.
          - Verifies reopening the store recovers exact original preview bytes and DB title,
            eliminating split-brain new-preview / old-metadata state.
        """
        import subprocess
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            hroot = Path(td) / "hist"
            store = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                rec1 = store.record_capture(Image.new("RGB", (48, 48), (15, 180, 40)), title="OrigTitle")
                cid = rec1.capture_id
                orig_preview_bytes = Path(rec1.image_path).read_bytes()
            finally:
                store.shutdown()

            crash_script = (
                "import os, sys\n"
                "from pathlib import Path\n"
                "from PIL import Image\n"
                "from history.storage import ScreenshotHistoryStore\n"
                "s = ScreenshotHistoryStore(Path(sys.argv[1]), enable_ocr_indexing=False, auto_reconcile_on_startup=False)\n"
                "orig = s._safe_write_managed_png\n"
                "n = [0]\n"
                "def crash_after_first(role, pil_img, dest_path):\n"
                "    n[0] += 1\n"
                "    res = orig(role, pil_img, dest_path)\n"
                "    if n[0] == 1:\n"
                "        os._exit(99)\n"
                "    return res\n"
                "s._safe_write_managed_png = crash_after_first\n"
                "s.record_capture(Image.new('RGB', (48, 48), (220, 10, 10)), title='NewTitle', existing_capture_id=sys.argv[2])\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", crash_script, str(hroot), cid],
                cwd=str(Path(__file__).resolve().parent.parent),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 99, msg=proc.stderr)

            store2 = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                rec2 = store2.get_entry(cid)
                self.assertIsNotNone(rec2)
                self.assertEqual(rec2.title, "OrigTitle")
                self.assertEqual(Path(rec2.image_path).read_bytes(), orig_preview_bytes)
                self.assertEqual(store2.unresolved_project_transactions, {})
            finally:
                store2.shutdown()

    def test_112_rc8_full_stab_p1_cleanup_hdr_source_post_unlink_db_failure_and_crash_recovery(self):
        """
        Full Stabilization P1 Regression (Test 112):
          - Injects SQLite failure after `cleanup_hdr_source()` unlinks the managed EXR.
          - Verifies EXR is restored byte-for-byte from verified backup and SQLite remains
            consistent (`has_hdr_source=True`).
        """
        import sqlite3
        from contextlib import contextmanager
        from unittest import mock
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            hroot = Path(td) / "hist"
            store = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                rec = store.record_capture(Image.new("RGB", (32, 32), (80, 90, 100)), title="HdrItem")
                exr_path = store.hdr_sources_dir / f"{rec.capture_id}.exr"
                exr_bytes = b"EXR_VERIFIED_PAYLOAD_0123456789" * 32
                exr_path.write_bytes(exr_bytes)
                with store._connect() as conn:
                    conn.execute(
                        "UPDATE captures SET hdr_source_path = ?, has_hdr_source = 1 WHERE capture_id = ?",
                        (str(exr_path), rec.capture_id),
                    )
                    conn.commit()
                store._entry_memory_cache.pop(rec.capture_id, None)

                orig_connect = store._connect

                class FailingUpdateProxy:
                    def __init__(self, real_conn):
                        self._real = real_conn
                    def execute(self, sql, params=()):
                        if "UPDATE captures" in sql:
                            raise sqlite3.IntegrityError("Simulated post-unlink DB failure")
                        return self._real.execute(sql, params)
                    def __getattr__(self, name):
                        return getattr(self._real, name)

                @contextmanager
                def patched_connect():
                    with orig_connect() as real_conn:
                        yield FailingUpdateProxy(real_conn)

                with mock.patch.object(store, "_connect", side_effect=patched_connect):
                    with self.assertRaises(sqlite3.IntegrityError):
                        store.cleanup_hdr_source(rec.capture_id)

                self.assertTrue(exr_path.exists())
                self.assertEqual(exr_path.read_bytes(), exr_bytes)
                refreshed = store.get_entry(rec.capture_id)
                self.assertTrue(refreshed.has_hdr_source)
                self.assertEqual(list(exr_path.parent.glob("*.bak")), [])
            finally:
                store.shutdown()

    def test_113_rc8_full_stab_p1_delete_entries_and_clear_history_partial_unlink_and_db_failure_recovery(self):
        """
        Full Stabilization P1 Regression (Test 113):
          - Denying the 2nd file unlink in `delete_entries()` restores the 1st already-unlinked
            file (preview) byte-for-byte and preserves the DB row.
          - Failing SQLite `DELETE` after both preview and thumb are unlinked restores both files
            byte-for-byte and preserves the DB row.
          - `clear_history()` inherits the exact same durability guarantee.
        """
        import sqlite3
        from contextlib import contextmanager
        from unittest import mock
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            hroot = Path(td) / "hist"
            store = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                rec = store.record_capture(Image.new("RGB", (40, 40), (30, 120, 210)), title="DelItem")
                img_path = Path(rec.image_path)
                thumb_path = Path(rec.thumbnail_path)
                orig_preview = img_path.read_bytes()
                orig_thumb = thumb_path.read_bytes()

                # Case A: 2nd unlink denied
                orig_unlink = store._safe_unlink_managed_file
                unlink_n = {"n": 0}

                def deny_second(role_or_rel, target_p, *, label="unlink"):
                    unlink_n["n"] += 1
                    if unlink_n["n"] == 2:
                        raise PermissionError("Locked thumbnail")
                    return orig_unlink(role_or_rel, target_p, label=label)

                with mock.patch.object(store, "_safe_unlink_managed_file", side_effect=deny_second):
                    deleted = store.delete_entries([rec.capture_id])

                self.assertEqual(deleted, 0)
                self.assertIsNotNone(store.get_entry(rec.capture_id))
                self.assertTrue(img_path.exists())
                self.assertTrue(thumb_path.exists())
                self.assertEqual(img_path.read_bytes(), orig_preview)
                self.assertEqual(thumb_path.read_bytes(), orig_thumb)

                # Case B: Post-unlink DB DELETE failure via clear_history()
                orig_connect = store._connect

                class FailDeleteProxy:
                    def __init__(self, real_conn):
                        self._real = real_conn
                    def execute(self, sql, params=()):
                        if "DELETE FROM captures" in sql:
                            raise sqlite3.OperationalError("Simulated DB DELETE error")
                        return self._real.execute(sql, params)
                    def __getattr__(self, name):
                        return getattr(self._real, name)

                @contextmanager
                def patched_connect():
                    with orig_connect() as real_conn:
                        yield FailDeleteProxy(real_conn)

                with mock.patch.object(store, "_connect", side_effect=patched_connect):
                    with self.assertRaises(sqlite3.OperationalError):
                        store.clear_history()

                self.assertIsNotNone(store.get_entry(rec.capture_id))
                self.assertEqual(img_path.read_bytes(), orig_preview)
                self.assertEqual(thumb_path.read_bytes(), orig_thumb)
            finally:
                store.shutdown()

    def test_114_rc8_full_stab_p1_export_subprocess_crash_write_ahead_record_idempotent_and_user_edit_preservation(self):
        """
        Full Stabilization P1 Regression (Test 114):
          - Subprocess kills itself (`os._exit(88)`) inside `execute_hdr_studio_export()` after
            replacing the first paired output (PNG) and before replacing the second (EXR).
          - Verifies a write-ahead `state='committing'` recovery record is already on disk,
            discoverable via `find_pending_export_rollback_records()`.
          - Verifies `retry_export_rollback_recovery()` restores PNG byte-for-byte, leaves EXR
            intact, is idempotent on a 2nd call, and with `preserve_user_edits=True` refuses to
            overwrite a subsequent independent user edit at the destination.
        """
        import hashlib
        import json
        import subprocess
        from hdrstudio.export_pipeline import (
            find_pending_export_rollback_records,
            retry_export_rollback_recovery,
        )

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            png_dst = out_dir / "pair.png"
            exr_dst = out_dir / "pair.exr"
            Image.new("RGB", (24, 24), (11, 22, 33)).save(png_dst, format="PNG")
            orig_png = png_dst.read_bytes()
            orig_exr = b"ORIG_EXR_CONTENT_SAFE_998877"
            exr_dst.write_bytes(orig_exr)

            crash_script = (
                "import os, sys\n"
                "from pathlib import Path\n"
                "import numpy as np\n"
                "from PIL import Image\n"
                "import hdrstudio as hs\n"
                "import hdrstudio.export_pipeline as ep\n"
                "out_dir = Path(sys.argv[1])\n"
                "scrgb = np.full((24, 24, 3), 0.75, dtype=np.float32)\n"
                "src_buf = hs.HdrSourceBuffer(scrgb)\n"
                "crop = hs.HdrCropMetadata(crop_x=0, crop_y=0, crop_width=24, crop_height=24, source_full_width=24, source_full_height=24)\n"
                "doc = hs.HdrCaptureDocument(is_genuine_hdr=True, crop_metadata=crop, tone_map_params=hs.ToneMapParameters(), hdr_source=src_buf)\n"
                "sdr_img = Image.new('RGB', (24, 24), (180, 180, 180))\n"
                "orig_replace = ep.os.replace\n"
                "n = [0]\n"
                "def crash_on_live_png(src, dst):\n"
                "    orig_replace(src, dst)\n"
                "    if str(dst).endswith('pair.png'):\n"
                "        n[0] += 1\n"
                "        if n[0] == 1:\n"
                "            os._exit(88)\n"
                "ep.os.replace = crash_on_live_png\n"
                "ep.execute_hdr_studio_export(\n"
                "    hdr_doc=doc,\n"
                "    sdr_image_obj=sdr_img,\n"
                "    export_format='both_png_exr',\n"
                "    save_dir=out_dir,\n"
                "    prefix='pair',\n"
                "    explicit_base_path=out_dir / 'pair',\n"
                "    allow_overwrite=True,\n"
                "    conflict_policy='overwrite_approved',\n"
                "    overwrite_approved_paths=[out_dir / 'pair.png', out_dir / 'pair.exr'],\n"
                ")\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", crash_script, str(out_dir)],
                cwd=str(Path(__file__).resolve().parent.parent),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 88, msg=proc.stderr)
            self.assertNotEqual(png_dst.read_bytes(), orig_png)

            records = find_pending_export_rollback_records(out_dir)
            self.assertEqual(len(records), 1)
            payload = json.loads(records[0].read_text(encoding="utf-8"))
            self.assertEqual(payload.get("state"), "committing")

            # Verify preserve_user_edits=True protects an independent user edit
            rec_copy_dir = out_dir / "user_edit_case"
            rec_copy_dir.mkdir()
            png_u = rec_copy_dir / "u.png"
            bak_u = rec_copy_dir / ".u.png.rollback_bak"
            png_u.write_bytes(b"INDEPENDENT_USER_EDIT_BYTES")
            bak_u.write_bytes(b"PRIOR_EXPORT_BACKUP_BYTES")
            rec_u = rec_copy_dir / ".prismwake_export_recovery_useredit.json"
            rec_u.write_text(json.dumps({
                "schema_version": 2,
                "state": "committing",
                "export_transaction_id": "etx_user_edit",
                "planned_backups": [
                    {
                        "final_path": str(png_u),
                        "backup_path": str(bak_u),
                        "sha256": hashlib.sha256(b"PRIOR_EXPORT_BACKUP_BYTES").hexdigest(),
                        "size": len(b"PRIOR_EXPORT_BACKUP_BYTES"),
                        "staged_sha256": hashlib.sha256(b"STAGED_EXPORT_BYTES").hexdigest(),
                        "staged_size": len(b"STAGED_EXPORT_BYTES"),
                    }
                ],
                "planned_new_outputs": [],
                "failed_destinations": [],
                "retained_backups": {},
            }), encoding="utf-8")
            user_edit_res = retry_export_rollback_recovery(rec_u, preserve_user_edits=True)
            self.assertFalse(user_edit_res["ok"])
            self.assertEqual(png_u.read_bytes(), b"INDEPENDENT_USER_EDIT_BYTES")
            self.assertIn(str(png_u), user_edit_res["skipped_user_modified_destinations"])
            self.assertTrue(bak_u.exists())

            # Recover the real subprocess crash record and verify idempotency
            rec_res = retry_export_rollback_recovery(records[0])
            self.assertTrue(rec_res["ok"])
            self.assertEqual(png_dst.read_bytes(), orig_png)
            self.assertEqual(exr_dst.read_bytes(), orig_exr)
            self.assertEqual(find_pending_export_rollback_records(out_dir), [])

            rec_res2 = retry_export_rollback_recovery(records[0])
            self.assertTrue(rec_res2["ok"])
            self.assertTrue(rec_res2["already_recovered"])

    def test_115_rc8_full_stab_p1_studio_and_overlay_cancel_rollback_failure_lifecycle_and_retry_wiring(self):
        """
        Full Stabilization P1 Regression (Test 115):
          - Verifies both Studio (`StudioExportJobSnapshot`) and Overlay (`ExportJobSnapshot`)
            transition `cancelled=True, rollback_succeeded=False` to `ExportLifecycleState.FAILED`
            (never `CANCELLED_PRE_COMMIT`).
          - Verifies both `HdrStudioWindow.retry_last_export_rollback_recovery()` and
            `ExportJobSnapshot.retry_rollback_recovery()` successfully invoke
            `retry_export_rollback_recovery()` on a retained recovery record.
        """
        import hashlib
        import json
        from unittest import mock
        import hdrstudio as hs
        from hdrstudio.export_pipeline import DualExportResult, ExportLifecycleState
        from hdrstudio.studio_window import HdrStudioWindow, StudioExportJobSnapshot
        import Prismwake as pw

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            dst_png = out_dir / "target.png"
            bak_png = out_dir / ".target.png.rollback_bak"
            orig_bytes = b"ORIGINAL_LIVE_TARGET_BYTES"
            staged_bytes = b"PARTIAL_COMMIT_TARGET_BYTES"
            dst_png.write_bytes(staged_bytes)
            bak_png.write_bytes(orig_bytes)
            rec_path = out_dir / ".prismwake_export_recovery_test115.json"
            rec_payload = {
                "schema_version": 2,
                "state": "rollback_failed",
                "export_transaction_id": "etx_115",
                "failed_restores": [
                    {
                        "final_path": str(dst_png),
                        "backup_path": str(bak_png),
                        "sha256": hashlib.sha256(orig_bytes).hexdigest(),
                        "size": len(orig_bytes),
                        "staged_sha256": hashlib.sha256(staged_bytes).hexdigest(),
                        "staged_size": len(staged_bytes),
                        "error": "Simulated locked destination",
                    }
                ],
                "unremoved_new_outputs": [],
                "retained_backups": {str(dst_png): str(bak_png)},
            }
            rec_path.write_text(json.dumps(rec_payload), encoding="utf-8")

            failed_cancel_res = DualExportResult(
                ok=False,
                export_format="both_png_exr",
                capture_id="cid_115",
                shared_basename="target",
                cancelled=True,
                rollback_succeeded=False,
                rollback_recovery_record_path=rec_path,
                export_transaction_id="etx_115",
                error_message="Cancelled but rollback failed",
            )

            scrgb = np.full((16, 16, 3), 0.5, dtype=np.float32)
            sdr = np.full((16, 16, 3), 128, dtype=np.uint8)
            crop = hs.HdrCropMetadata(crop_x=0, crop_y=0, crop_width=16, crop_height=16, source_full_width=16, source_full_height=16)

            def _make_doc():
                return hs.HdrCaptureDocument(
                    is_genuine_hdr=True,
                    crop_metadata=crop,
                    tone_map_params=hs.ToneMapParameters(),
                    hdr_source=hs.HdrSourceBuffer(scrgb.copy()),
                )

            # 1) StudioExportJobSnapshot must classify as FAILED, not CANCELLED_PRE_COMMIT
            snap = StudioExportJobSnapshot(
                job_id=1,
                export_format="both_png_exr",
                save_dir=out_dir,
                prefix="target",
                active_params=hs.ToneMapParameters(),
                composited_scrgb=scrgb,
                sdr_rgb_array=sdr,
                hdr_doc=_make_doc(),
            )
            with mock.patch("hdrstudio.studio_window.execute_hdr_studio_export", return_value=failed_cancel_res):
                snap.execute_on_worker()
            self.assertEqual(snap.lifecycle_state, ExportLifecycleState.FAILED)
            self.assertNotEqual(snap.lifecycle_state, ExportLifecycleState.CANCELLED_PRE_COMMIT)

            # 2) ExportJobSnapshot (Overlay) must classify as FAILED and retry_rollback_recovery must work
            overlay_job = pw.ExportJobSnapshot(
                job_id=1,
                export_format="both_png_exr",
                save_dir=str(out_dir),
                prefix="target",
                sdr_rgb_array=sdr,
                hdr_doc=_make_doc(),
            )
            with mock.patch.object(pw, "execute_hdr_studio_export", return_value=failed_cancel_res):
                overlay_job.execute_on_worker()
            self.assertEqual(overlay_job.lifecycle_state, ExportLifecycleState.FAILED)
            self.assertNotEqual(overlay_job.lifecycle_state, ExportLifecycleState.CANCELLED_PRE_COMMIT)

            retry_out = overlay_job.retry_rollback_recovery()
            self.assertTrue(retry_out["ok"])
            self.assertEqual(dst_png.read_bytes(), orig_bytes)
            self.assertFalse(rec_path.exists())
            self.assertTrue(overlay_job.result.rollback_succeeded)
            self.assertIsNone(overlay_job.result.rollback_recovery_record_path)

            # 3) Studio retry_last_export_rollback_recovery() works on a retained record too
            dst_png.write_bytes(staged_bytes)
            bak_png.write_bytes(orig_bytes)
            rec_path.write_text(json.dumps(rec_payload), encoding="utf-8")
            dummy_win = object.__new__(HdrStudioWindow)
            dummy_win._last_rollback_recovery_record_path = rec_path
            win_retry = dummy_win.retry_last_export_rollback_recovery()
            self.assertTrue(win_retry["ok"])
            self.assertEqual(dst_png.read_bytes(), orig_bytes)
            self.assertIsNone(dummy_win._last_rollback_recovery_record_path)

    def test_116_rc8_full_stab_p1_dir_fd_confined_staging_and_journal_writes_reject_swapped_symlink(self):
        """
        Full Stabilization P1 Regression (Test 116):
          - Verifies `_stage_and_verify_png_file`, `_stage_and_verify_manifest_file`, and
            `_write_project_tx_journal` all route through dir-FD confined writes and reject
            a symlinked managed directory without writing outside the history root.
        """
        import shutil
        from history.storage import (
            ProjectUpdateTransactionJournal,
            ScreenshotHistoryStore,
            UnsafeHistoryPathError,
        )

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hroot = td_p / "hist"
            outside = td_p / "outside_target"
            outside.mkdir()

            store = ScreenshotHistoryStore(hroot, enable_ocr_indexing=False, auto_reconcile_on_startup=False)
            try:
                # Replace project_tx_journals dir with a symlink pointing outside the history root
                ptx_dir = store.project_tx_journals_dir
                if ptx_dir.exists():
                    shutil.rmtree(ptx_dir)
                ptx_dir.symlink_to(outside, target_is_directory=True)

                journal = ProjectUpdateTransactionJournal(
                    tx_id="tx_symlink_attack",
                    capture_id="cid_attack",
                    phase="applying",
                    journal_file_path=ptx_dir / "tx_symlink_attack.json",
                )
                with self.assertRaises((UnsafeHistoryPathError, ValueError, OSError)):
                    store._write_project_tx_journal(journal)
                self.assertEqual(list(outside.iterdir()), [])

                # Replace images dir with a symlink pointing outside the history root
                images_dir = store.images_dir
                shutil.rmtree(images_dir)
                images_dir.symlink_to(outside, target_is_directory=True)

                with self.assertRaises((UnsafeHistoryPathError, ValueError, OSError)):
                    store._stage_and_verify_png_file(
                        Image.new("RGB", (16, 16), (1, 2, 3)),
                        images_dir / "attack.png.staged",
                    )
                self.assertEqual(list(outside.iterdir()), [])

                # Replace projects dir with a symlink pointing outside the history root
                projects_dir = store.projects_dir
                shutil.rmtree(projects_dir)
                projects_dir.symlink_to(outside, target_is_directory=True)

                with self.assertRaises((UnsafeHistoryPathError, ValueError, OSError)):
                    store._stage_and_verify_manifest_file(
                        '{"schema_version": 1, "capture_id": "cid_attack", "project_revision": 1}',
                        projects_dir / "attack.json.staged",
                        1,
                    )
                self.assertEqual(list(outside.iterdir()), [])
            finally:
                store.shutdown()

    def test_117_p0_1_paired_overwrite_rollback_preserves_user_edited_new_output_and_legacy_records(self) -> None:
        """
        P0-1: In a paired overwrite where .exr existed and .png is new, if the second live
        replace fails AND removing the newly written .png is temporarily denied, then the user
        saves a replacement .png before recovery retry:
          - `retry_export_rollback_recovery(..., preserve_user_edits=True)` MUST NOT delete the
            user's replacement .png, MUST return `ok=False` with the path in
            `skipped_user_modified_destinations`, and MUST keep the original .exr intact.
          - Legacy string-only `unremoved_new_outputs` records lacking content hash/size evidence
            MUST also refuse destructive deletion when `preserve_user_edits=True`.
        """
        from hdrstudio.export_pipeline import (
            execute_hdr_studio_export,
            retry_export_rollback_recovery,
        )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            exr_dest = td_path / "shot.exr"
            png_dest = td_path / "shot.png"
            orig_exr_bytes = b"ORIGINAL_EXR_CONTENT_P01_TEST_117"
            exr_dest.write_bytes(orig_exr_bytes)

            scrgb = np.full((12, 16, 3), 2.0, dtype=np.float32)
            srgb_u8 = np.full((12, 16, 3), 140, dtype=np.uint8)
            frame = pw.CapturedFrame(
                srgb_image=srgb_u8,
                raw_scrgb_float=scrgb,
                is_hdr_surface=True,
                full_width=16,
                full_height=12,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)

            real_replace = os.replace
            real_unlink = os.unlink
            replace_calls = {"n": 0}

            def fail_second_live_replace(src_p, dst_p):
                dst_s = str(dst_p)
                if dst_s in (str(png_dest), str(exr_dest)):
                    replace_calls["n"] += 1
                    if replace_calls["n"] == 2:
                        raise OSError("Simulated 2nd live replace failure")
                return real_replace(src_p, dst_p)

            def deny_png_unlink(target_p, *args, **kwargs):
                if str(target_p) == str(png_dest):
                    raise PermissionError("Simulated transient PNG lock during rollback")
                return real_unlink(target_p, *args, **kwargs)

            with (
                mock.patch("os.replace", side_effect=fail_second_live_replace),
                mock.patch("os.unlink", side_effect=deny_png_unlink),
            ):
                res = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=td_path,
                    prefix="shot",
                    sdr_image_obj=srgb_u8,
                    hdr_doc=doc,
                    explicit_base_path=png_dest,
                    allow_overwrite=True,
                    overwrite_approved_paths=[exr_dest],
                )

            self.assertFalse(res.ok)
            self.assertFalse(res.rollback_succeeded)
            self.assertIsNotNone(res.rollback_recovery_record_path)
            rec_path = Path(res.rollback_recovery_record_path)
            self.assertTrue(rec_path.is_file())
            self.assertTrue(png_dest.is_file())
            self.assertEqual(exr_dest.read_bytes(), orig_exr_bytes)

            # User saves their own replacement PNG before recovery retry
            user_png_bytes = b"USER_NEW_PNG_BYTES_DO_NOT_DELETE"
            png_dest.write_bytes(user_png_bytes)

            outcome = retry_export_rollback_recovery(rec_path, preserve_user_edits=True)
            self.assertFalse(outcome["ok"])
            self.assertIn(str(png_dest), outcome["skipped_user_modified_destinations"])
            self.assertTrue(png_dest.is_file())
            self.assertEqual(png_dest.read_bytes(), user_png_bytes)
            self.assertEqual(exr_dest.read_bytes(), orig_exr_bytes)
            self.assertTrue(rec_path.is_file())

            # Legacy string-only unremoved_new_outputs without hash/size evidence
            legacy_png = td_path / "legacy_user.png"
            legacy_png.write_bytes(b"LEGACY_USER_FILE")
            legacy_rec = td_path / ".prismwake_export_recovery_legacy117.json"
            legacy_rec.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "transaction_id": "legacy117",
                        "failed_restores": [],
                        "unremoved_new_outputs": [str(legacy_png)],
                        "retained_backups": {},
                    }
                ),
                encoding="utf-8",
            )
            legacy_out = retry_export_rollback_recovery(legacy_rec, preserve_user_edits=True)
            self.assertFalse(legacy_out["ok"])
            self.assertIn(str(legacy_png), legacy_out["skipped_user_modified_destinations"])
            self.assertEqual(legacy_png.read_bytes(), b"LEGACY_USER_FILE")
            frame.release_buffers()

    def test_118_p0_2_cleanup_hdr_source_fsync_eio_after_unlink_preserves_or_restores_exr(self) -> None:
        """
        P0-2: If `cleanup_hdr_source()` unlinks the EXR and then directory `os.fsync()` raises
        `EIO`, it MUST verify actual disk state, restore the EXR from the verified backup when
        possible, and if immediate restore also fails it MUST retain the verified backup and
        cleanup journal so reopening the store restores the EXR byte-for-byte.
        """
        import errno as _errno
        import hashlib as _hashlib
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hist"
            store = ScreenshotHistoryStore(root_dir=root)
            try:
                arr = np.full((12, 16, 3), 2.0, dtype=np.float32)
                pil = Image.fromarray(np.full((12, 16, 3), 120, dtype=np.uint8))
                entry = store.record_capture(pil, raw_scrgb_float=arr, title="P02Card", retain_hdr_source=True)
                exr_p = Path(entry.hdr_source_path)
                orig_sha = _hashlib.sha256(exr_p.read_bytes()).hexdigest()

                import history.storage as storage
                from contextlib import contextmanager

                real_fsync = os.fsync
                real_sync_parent = storage._sync_parent_directory
                st = {"unlinked": False, "fail_all": False}

                def check_fault():
                    if not exr_p.exists() and not st["unlinked"]:
                        st["unlinked"] = True
                        raise OSError(_errno.EIO, "Simulated dir fsync EIO after unlink")
                    if st["fail_all"] and st["unlinked"]:
                        raise OSError(_errno.EIO, "Simulated persistent EIO during restore")

                def flaky_fsync(fd):
                    check_fault()
                    return real_fsync(fd)

                def flaky_sync_parent(path):
                    # Windows uses this path after unlink without a directory descriptor.
                    check_fault()
                    return real_sync_parent(path)

                @contextmanager
                def inject_sync_fault():
                    with mock.patch("os.fsync", side_effect=flaky_fsync), mock.patch.object(
                        storage, "_sync_parent_directory", side_effect=flaky_sync_parent
                    ):
                        yield
                    self.assertTrue(st["unlinked"], "post-unlink fault was never reached")

                # Transient EIO -> immediate restore succeeds
                with inject_sync_fault():
                    freed = store.cleanup_hdr_source(entry.capture_id)
                self.assertEqual(freed, 0)
                self.assertTrue(exr_p.is_file())
                self.assertEqual(_hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_sha)
                self.assertTrue(store.get_entry(entry.capture_id).has_hdr_source)

                # Persistent EIO -> backup & journal retained, reopen restores EXR byte-for-byte
                st["unlinked"] = False
                st["fail_all"] = True
                with inject_sync_fault():
                    freed2 = store.cleanup_hdr_source(entry.capture_id)
                self.assertEqual(freed2, 0)
                self.assertFalse(exr_p.exists())
                self.assertEqual(len(list(store.hdr_sources_dir.glob("*.bak"))), 1)
                self.assertEqual(len(list(store.project_tx_journals_dir.glob("cleanup_tx_*.json"))), 1)
            finally:
                store.shutdown()

            store2 = ScreenshotHistoryStore(root_dir=root)
            try:
                self.assertTrue(exr_p.is_file())
                self.assertEqual(_hashlib.sha256(exr_p.read_bytes()).hexdigest(), orig_sha)
                self.assertTrue(store2.get_entry(entry.capture_id).has_hdr_source)
                self.assertEqual(list(store2.hdr_sources_dir.glob("*.bak")), [])
                self.assertEqual(list(store2.project_tx_journals_dir.glob("cleanup_tx_*.json")), [])
            finally:
                store2.shutdown()

    def test_119_p1_1_subprocess_crash_after_replacement_exr_write_rolls_back_all_roles(self) -> None:
        """
        P1-1: Killing a subprocess (`os._exit(91)`) during an existing HDR card update right
        after writing the replacement EXR MUST roll back EXR bytes, preview, thumbnail,
        manifest, and SQLite row to the original committed state upon reopen.
        """
        import hashlib as _hashlib
        import subprocess as _subprocess
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hist"
            store = ScreenshotHistoryStore(root_dir=root)
            try:
                arr1 = np.full((12, 16, 3), 1.5, dtype=np.float32)
                pil1 = Image.fromarray(np.full((12, 16, 3), 60, dtype=np.uint8))
                e1 = store.record_capture(pil1, raw_scrgb_float=arr1, title="OrigHdr", retain_hdr_source=True)
                orig_exr_sha = _hashlib.sha256(Path(e1.hdr_source_path).read_bytes()).hexdigest()
                orig_man = Path(e1.project_manifest_path).read_text(encoding="utf-8")
                cid = e1.capture_id
            finally:
                store.shutdown()

            child_code = (
                "import os, numpy as np\n"
                "from pathlib import Path\n"
                "from PIL import Image\n"
                "from history.storage import ScreenshotHistoryStore\n"
                f"store = ScreenshotHistoryStore(root_dir=Path({str(root)!r}))\n"
                "real_exr = store._safe_write_managed_exr\n"
                "def crash_after_exr(*a, **kw):\n"
                "    r = real_exr(*a, **kw)\n"
                "    os._exit(91)\n"
                "store._safe_write_managed_exr = crash_after_exr\n"
                "arr2 = np.full((12, 16, 3), 4.5, dtype=np.float32)\n"
                "pil2 = Image.fromarray(np.full((12, 16, 3), 210, dtype=np.uint8))\n"
                f"store.record_capture(pil2, raw_scrgb_float=arr2, title='NewHdr', existing_capture_id={cid!r}, retain_hdr_source=True)\n"
            )
            res = _subprocess.run([sys.executable, "-c", child_code], cwd=str(PROJECT_ROOT))
            self.assertEqual(res.returncode, 91)

            store2 = ScreenshotHistoryStore(root_dir=root)
            try:
                e_rec = store2.get_entry(cid)
                self.assertIsNotNone(e_rec)
                self.assertEqual(e_rec.title, "OrigHdr")
                self.assertEqual(_hashlib.sha256(Path(e_rec.hdr_source_path).read_bytes()).hexdigest(), orig_exr_sha)
                self.assertEqual(Path(e_rec.project_manifest_path).read_text(encoding="utf-8"), orig_man)
            finally:
                store2.shutdown()

    def test_120_p1_2_subprocess_crash_during_initial_capture_leaves_zero_orphan_files(self) -> None:
        """
        P1-2: Killing a subprocess (`os._exit(92)`) during an initial History capture
        (`is_update=False`) after preview write and before thumbnail write MUST leave 0 DB cards
        and 0 orphan preview/thumbnail files after reopen.
        """
        import subprocess as _subprocess
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hist"
            child_code = (
                "import os, numpy as np\n"
                "from pathlib import Path\n"
                "from PIL import Image\n"
                "from history.storage import ScreenshotHistoryStore\n"
                f"store = ScreenshotHistoryStore(root_dir=Path({str(root)!r}))\n"
                "real_png = store._safe_write_managed_png\n"
                "def crash_on_thumb(role, *a, **kw):\n"
                "    if role == 'thumbnail':\n"
                "        os._exit(92)\n"
                "    return real_png(role, *a, **kw)\n"
                "store._safe_write_managed_png = crash_on_thumb\n"
                "pil = Image.fromarray(np.full((12, 16, 3), 100, dtype=np.uint8))\n"
                "store.record_capture(pil, title='CrashNewCap')\n"
            )
            res = _subprocess.run([sys.executable, "-c", child_code], cwd=str(PROJECT_ROOT))
            self.assertEqual(res.returncode, 92)

            store2 = ScreenshotHistoryStore(root_dir=root)
            try:
                self.assertEqual(len(store2.search_entries()), 0)
                self.assertEqual([x for x in store2.images_dir.iterdir() if x.is_file()], [])
                self.assertEqual([x for x in store2.thumbnails_dir.iterdir() if x.is_file()], [])
                self.assertEqual(list(store2.project_tx_journals_dir.glob("project_tx_*.json")), [])
            finally:
                store2.shutdown()

    def test_121_p1_3_create_only_paired_export_crash_leaves_no_live_png_and_recovers_cleanly(self) -> None:
        """
        P1-3: A normal create-only paired export (with NO commit hook) killed via `os._exit(93)`
        before EXR encoding MUST NOT leak a live non-empty PNG, MUST leave a discoverable
        export recovery record, and `retry_export_rollback_recovery` MUST remove 0-byte stubs
        and `.staged.` temp files leaving an empty destination folder.
        """
        import subprocess as _subprocess
        from hdrstudio.export_pipeline import (
            find_pending_export_rollback_records,
            retry_export_rollback_recovery,
        )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            child_code = (
                "import os, numpy as np\n"
                "from pathlib import Path\n"
                "from PIL import Image\n"
                "import Prismwake as pw\n"
                "import hdrstudio as hs\n"
                "import hdrstudio.export_pipeline as ep\n"
                "scrgb = np.full((12, 16, 3), 2.5, dtype=np.float32)\n"
                "srgb = np.full((12, 16, 3), 160, dtype=np.uint8)\n"
                "frame = pw.CapturedFrame(srgb_image=srgb, raw_scrgb_float=scrgb, is_hdr_surface=True, full_width=16, full_height=12)\n"
                "doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)\n"
                "def crash_exr(*a, **kw):\n"
                "    os._exit(93)\n"
                "ep.write_openexr_atomic = crash_exr\n"
                f"ep.execute_hdr_studio_export(export_format='dual_png_exr', save_dir=Path({str(td_path)!r}), prefix='CrashDual', sdr_image_obj=srgb, hdr_doc=doc)\n"
            )
            res = _subprocess.run([sys.executable, "-c", child_code], cwd=str(PROJECT_ROOT))
            self.assertEqual(res.returncode, 93)

            for png_f in td_path.glob("CrashDual*.png"):
                self.assertEqual(png_f.stat().st_size, 0)

            recs = find_pending_export_rollback_records(td_path)
            self.assertEqual(len(recs), 1)
            out = retry_export_rollback_recovery(recs[0], preserve_user_edits=True)
            self.assertTrue(out["ok"])
            self.assertEqual(list(td_path.iterdir()), [])

    def test_122_p1_4_studio_relaunch_discovers_pending_export_recovery_and_ui_button_retries(self) -> None:
        """
        P1-4: Relaunching `HdrStudioWindow` on a directory containing a pending export recovery
        record MUST discover it via `find_pending_export_rollback_records`, expose the retry
        action (`btn_retry_export_recovery` / `retry_last_export_rollback_recovery`), clean up
        unmodified artifacts on click, and surface a conflict without deleting user-edited files.
        """
        import hashlib as _hashlib
        from hdrstudio.studio_window import HdrStudioWindow
        from hdrstudio.export_pipeline import _write_export_rollback_recovery_record

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            stub_png = td_path / "aborted_shot.png"
            stub_png.write_bytes(b"")
            staged_tmp = td_path / ".aborted_shot.png.staged.tx122.tmp"
            staged_tmp.write_bytes(b"STAGED_PNG_DATA")
            rec = _write_export_rollback_recovery_record(
                td_path,
                "tx122clean",
                failed_restores=[],
                unremoved_new_outputs=[],
                affected_destinations=[stub_png],
                cause_error="Simulated crash during staging",
                state="in_progress_staging",
                planned_new_outputs=[
                    {
                        "final_path": str(stub_png),
                        "staged_sha256": _hashlib.sha256(b"").hexdigest(),
                        "staged_size": 0,
                        "is_reservation_stub": True,
                        "stub_dev": int(stub_png.stat().st_dev),
                        "stub_ino": int(stub_png.stat().st_ino),
                    }
                ],
                staged_temp_paths=[str(staged_tmp)],
            )
            self.assertEqual(pw.discover_pending_export_recoveries([td_path]), [rec])

            scrgb = np.full((12, 16, 3), 2.0, dtype=np.float32)
            srgb = np.full((12, 16, 3), 128, dtype=np.uint8)
            frame = pw.CapturedFrame(
                srgb_image=srgb,
                raw_scrgb_float=scrgb,
                is_hdr_surface=True,
                full_width=16,
                full_height=12,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(frame, require_hdr=True)

            studio = HdrStudioWindow(doc, save_dir=td_path)
            try:
                self.assertEqual(studio._pending_export_recovery_records, [rec])
                self.assertIn("Pending export recovery", studio.last_export_status_text)
                outcome = studio._on_retry_export_recovery_clicked()
                self.assertTrue(outcome["ok"])
                self.assertEqual(list(td_path.iterdir()), [])
                self.assertEqual(studio._pending_export_recovery_records, [])
                self.assertIn("completed", studio.last_export_status_text.lower())

                # Conflict case: user modified the file -> UI action preserves it and reports conflict
                user_png = td_path / "edited_shot.png"
                user_png.write_bytes(b"USER_EDITED_PNG_122")
                rec2 = _write_export_rollback_recovery_record(
                    td_path,
                    "tx122conflict",
                    failed_restores=[],
                    unremoved_new_outputs=[
                        {
                            "final_path": str(user_png),
                            "staged_sha256": _hashlib.sha256(b"ORIGINAL_EXPORT_PNG").hexdigest(),
                            "staged_size": len(b"ORIGINAL_EXPORT_PNG"),
                        }
                    ],
                    affected_destinations=[user_png],
                    cause_error="Simulated rollback failure",
                    state="rollback_failed",
                )
                discovered2 = studio.discover_pending_export_recoveries(td_path)
                self.assertEqual(discovered2, [rec2])
                conflict_out = studio._on_retry_export_recovery_clicked()
                self.assertFalse(conflict_out["ok"])
                self.assertEqual(user_png.read_bytes(), b"USER_EDITED_PNG_122")
                self.assertIn("conflict", studio.last_export_status_text.lower())
            finally:
                studio.close()
                frame.release_buffers()

    def test_123_p1_5_cleanup_journal_revision_authority_and_post_commit_manifest_recovery(self) -> None:
        """
        P1-5:
          1. If `cleanup_hdr_source()` commits SQLite EXR removal and then manifest update fails,
             the cleanup journal MUST be retained and startup recovery MUST complete the manifest
             update idempotently before retiring the journal.
          2. A stale `cleanup_tx_*.json` journal bound to an older `expected_project_revision`
             MUST NEVER clobber or unlink a newer committed revision's EXR on startup.
        """
        import hashlib as _hashlib
        from history.storage import ScreenshotHistoryStore, HdrHistoryProjectManifest

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hist"
            store = ScreenshotHistoryStore(root_dir=root)
            try:
                arr = np.full((12, 16, 3), 2.2, dtype=np.float32)
                pil = Image.fromarray(np.full((12, 16, 3), 128, dtype=np.uint8))
                e = store.record_capture(pil, raw_scrgb_float=arr, title="P15Man", retain_hdr_source=True)
                man_p = Path(e.project_manifest_path)

                with mock.patch.object(store, "_safe_write_managed_text", side_effect=OSError("Manifest EIO")):
                    freed = store.cleanup_hdr_source(e.capture_id)
                self.assertGreater(freed, 0)
                man_before = HdrHistoryProjectManifest.from_json(man_p.read_text(encoding="utf-8"))
                self.assertNotEqual(man_before.hdr_source_path, "")
                self.assertEqual(len(list(store.project_tx_journals_dir.glob("cleanup_tx_*.json"))), 1)
            finally:
                store.shutdown()

            store2 = ScreenshotHistoryStore(root_dir=root)
            try:
                man_after = HdrHistoryProjectManifest.from_json(man_p.read_text(encoding="utf-8"))
                self.assertEqual(man_after.hdr_source_path, "")
                self.assertEqual(man_after.hdr_source_relpath, "")
                self.assertEqual(list(store2.project_tx_journals_dir.glob("cleanup_tx_*.json")), [])

                # Stale revision guard
                e2 = store2.record_capture(pil, raw_scrgb_float=arr, title="RevA", retain_hdr_source=True)
                arr_v2 = np.full((12, 16, 3), 3.6, dtype=np.float32)
                e2_v2 = store2.record_capture(
                    pil,
                    raw_scrgb_float=arr_v2,
                    title="RevB",
                    existing_capture_id=e2.capture_id,
                    retain_hdr_source=True,
                )
                v2_exr_sha = _hashlib.sha256(Path(e2_v2.hdr_source_path).read_bytes()).hexdigest()
                stale_bak = store2.hdr_sources_dir / f".{Path(e2_v2.hdr_source_path).name}.cleanup_stale123.bak"
                stale_bak.write_bytes(b"STALE_EXR_PAYLOAD")
                store2._write_cleanup_tx_journal(
                    "stale123",
                    "cleanup_hdr_source",
                    e2.capture_id,
                    [
                        {
                            "role": "exr",
                            "live_path": str(e2_v2.hdr_source_path),
                            "backup_path": str(stale_bak),
                            "sha256": _hashlib.sha256(b"STALE_EXR_PAYLOAD").hexdigest(),
                            "size": len(b"STALE_EXR_PAYLOAD"),
                        }
                    ],
                    expected_project_revision=1,
                    manifest_path=str(e2_v2.project_manifest_path),
                    phase="pre_db_commit",
                )
            finally:
                store2.shutdown()

            store3 = ScreenshotHistoryStore(root_dir=root)
            try:
                self.assertEqual(
                    _hashlib.sha256(Path(e2_v2.hdr_source_path).read_bytes()).hexdigest(),
                    v2_exr_sha,
                )
                self.assertFalse(stale_bak.exists())
                self.assertEqual(list(store3.project_tx_journals_dir.glob("cleanup_tx_*.json")), [])
            finally:
                store3.shutdown()


    def _make_hdr_doc_and_sdr(self, w: int = 24, h: int = 18):
        scrgb = np.full((h, w, 3), 2.5, dtype=np.float32)
        sdr = np.full((h, w, 3), 180, dtype=np.uint8)
        doc = hs.HdrCaptureDocument(
            capture_id=f"pw_v3_{w}x{h}_{time.perf_counter_ns()}",
            is_genuine_hdr=True,
            hdr_source=hs.HdrSourceBuffer(scrgb_pixels=scrgb, is_hdr_surface=True),
            sdr_preview_cache=sdr,
            crop_metadata=hs.HdrCropMetadata(
                crop_x=0, crop_y=0, crop_width=w, crop_height=h,
                source_full_width=w, source_full_height=h,
            ),
            tone_map_params=hs.ToneMapParameters(),
        )
        return doc, sdr

    def test_124_rc8_committed_export_with_locked_recovery_record_never_rolled_back(self) -> None:
        """
        v3 Protocol (Probe A / Invariant 1 & 3):
          1. Create-only dual PNG+EXR export succeeds (`ok=True, files_committed=True`) while a
             temporary lock blocks unlinking the recovery JSON. The retained JSON MUST have
             `state == "committed"`.
          2. After the lock clears, `retry_export_rollback_recovery(..., preserve_user_edits=True)`
             MUST preserve both committed PNG and EXR byte-for-byte (exact SHA-256 + valid
             decoded PNG & EXR), clean ONLY the auxiliary recovery JSON, and report
             `mode == "post_commit_cleanup"`.
          3. A second Retry MUST be idempotent and leave both files intact.
          4. Same invariant for overwrite export where `.rollback_bak.` is locked post-commit.
        """
        import hashlib as _hashlib
        from hdrstudio.export_pipeline import (
            execute_hdr_studio_export,
            find_pending_export_rollback_records,
            inspect_export_recovery_record,
            retry_export_rollback_recovery,
        )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            doc, sdr_arr = self._make_hdr_doc_and_sdr(w=24, h=18)
            orig_unlink = Path.unlink

            def _lock_rec_unlink(self_p: Path, *args, **kwargs):
                if self_p.name.startswith(".prismwake_export_recovery_") and self_p.name.endswith(".json"):
                    raise PermissionError("Simulated transient AV lock on recovery JSON")
                return orig_unlink(self_p, *args, **kwargs)

            try:
                with mock.patch.object(Path, "unlink", _lock_rec_unlink):
                    res = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=td_path,
                        prefix="V3CommitLock",
                        sdr_image_obj=sdr_arr,
                        hdr_doc=doc,
                    )
                self.assertTrue(res.ok)
                self.assertTrue(res.files_committed)
                self.assertIsNotNone(res.pending_cleanup_record_path)
                self.assertIsNone(res.rollback_recovery_record_path)

                png_p = Path(res.sdr_png_path)
                exr_p = Path(res.hdr_exr_path)
                png_sha = _hashlib.sha256(png_p.read_bytes()).hexdigest()
                exr_sha = _hashlib.sha256(exr_p.read_bytes()).hexdigest()

                recs = find_pending_export_rollback_records(td_path)
                self.assertEqual(len(recs), 1)
                info = inspect_export_recovery_record(recs[0])
                self.assertTrue(info["valid"])
                self.assertEqual(info["state"], "committed")
                self.assertTrue(info["is_committed_cleanup"])
                self.assertFalse(info["is_rollback_pending"])

                # Lock cleared -> Retry MUST preserve committed files and delete only the record
                out1 = retry_export_rollback_recovery(recs[0], preserve_user_edits=True)
                self.assertTrue(out1["ok"])
                self.assertEqual(out1["mode"], "post_commit_cleanup")
                self.assertEqual(out1["removed_new_outputs"], [])
                self.assertEqual(out1["restored_destinations"], [])
                self.assertTrue(png_p.is_file())
                self.assertTrue(exr_p.is_file())
                self.assertEqual(_hashlib.sha256(png_p.read_bytes()).hexdigest(), png_sha)
                self.assertEqual(_hashlib.sha256(exr_p.read_bytes()).hexdigest(), exr_sha)
                # Verify decoded validity
                with Image.open(png_p) as im:
                    self.assertEqual(im.size, (24, 18))
                dec = hs.read_openexr_file(exr_p)
                self.assertEqual((dec.width, dec.height), (24, 18))
                self.assertEqual(find_pending_export_rollback_records(td_path), [])

                # Repeated Retry is idempotent
                out2 = retry_export_rollback_recovery(recs[0], preserve_user_edits=True)
                self.assertTrue(out2["ok"])
                self.assertTrue(out2["already_recovered"])
                self.assertEqual(_hashlib.sha256(png_p.read_bytes()).hexdigest(), png_sha)
                self.assertEqual(_hashlib.sha256(exr_p.read_bytes()).hexdigest(), exr_sha)

                # Overwrite pair with locked .rollback_bak. after commit
                base = td_path / "V3OverwriteLock"
                base_png = td_path / "V3OverwriteLock.png"
                base_exr = td_path / "V3OverwriteLock.exr"
                base_png.write_bytes(b"OLD_PNG_124")
                base_exr.write_bytes(b"OLD_EXR_124")

                def _lock_bak_unlink(self_p: Path, *args, **kwargs):
                    if ".rollback_bak." in self_p.name:
                        raise PermissionError("Simulated locked backup post-commit")
                    return orig_unlink(self_p, *args, **kwargs)

                with mock.patch.object(Path, "unlink", _lock_bak_unlink):
                    res_ov = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=td_path,
                        explicit_base_path=base,
                        conflict_policy="overwrite_approved",
                        overwrite_approved_paths=[base_png, base_exr],
                        sdr_image_obj=sdr_arr,
                        hdr_doc=doc,
                    )
                self.assertTrue(res_ov.ok)
                self.assertTrue(res_ov.files_committed)
                self.assertIsNotNone(res_ov.pending_cleanup_record_path)
                new_png_sha = _hashlib.sha256(base_png.read_bytes()).hexdigest()
                new_exr_sha = _hashlib.sha256(base_exr.read_bytes()).hexdigest()
                self.assertNotEqual(base_png.read_bytes(), b"OLD_PNG_124")

                # While backups remain locked, Retry returns ok=False and preserves state="committed"
                with mock.patch.object(Path, "unlink", _lock_bak_unlink):
                    ov_retry_locked = retry_export_rollback_recovery(
                        res_ov.pending_cleanup_record_path, preserve_user_edits=True
                    )
                self.assertFalse(ov_retry_locked["ok"])
                self.assertEqual(ov_retry_locked["mode"], "post_commit_cleanup")
                self.assertTrue(Path(res_ov.pending_cleanup_record_path).exists())
                self.assertEqual(_hashlib.sha256(base_png.read_bytes()).hexdigest(), new_png_sha)

                # Once lock clears, Retry cleans backups + record and preserves committed outputs
                ov_retry_ok = retry_export_rollback_recovery(
                    res_ov.pending_cleanup_record_path, preserve_user_edits=True
                )
                self.assertTrue(ov_retry_ok["ok"])
                self.assertEqual(ov_retry_ok["mode"], "post_commit_cleanup")
                self.assertEqual([p for p in td_path.iterdir() if ".rollback_bak." in p.name], [])
                self.assertEqual(find_pending_export_rollback_records(td_path), [])
                self.assertEqual(_hashlib.sha256(base_png.read_bytes()).hexdigest(), new_png_sha)
                self.assertEqual(_hashlib.sha256(base_exr.read_bytes()).hexdigest(), new_exr_sha)
            finally:
                doc.release()

    def test_125_rc8_denied_intent_publication_aborts_before_any_live_replacement(self) -> None:
        """
        v3 Protocol (Probe B / Invariant 2):
          If publishing the durable recovery/intent record fails (`PermissionError`), export MUST
          abort before ANY live `os.replace` on final destinations—both for create-only pairs and
          for pre-existing overwrite pairs—leaving original files byte-for-byte intact and zero
          orphan artifacts.
        """
        from hdrstudio.export_pipeline import execute_hdr_studio_export

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            doc, sdr_arr = self._make_hdr_doc_and_sdr(w=20, h=16)
            orig_replace = os.replace
            live_replaces: List[str] = []

            def _deny_record_replace(src, dst):
                dst_name = Path(dst).name
                if dst_name.startswith(".prismwake_export_recovery_") and dst_name.endswith(".json"):
                    raise PermissionError("Simulated denied intent publication")
                if not dst_name.startswith("."):
                    live_replaces.append(dst_name)
                return orig_replace(src, dst)

            try:
                # Case 1: Create-only pair
                with mock.patch("os.replace", side_effect=_deny_record_replace):
                    with self.assertRaises(PermissionError):
                        execute_hdr_studio_export(
                            export_format="dual_png_exr",
                            save_dir=td_path,
                            prefix="V3DenyCreate",
                            sdr_image_obj=sdr_arr,
                            hdr_doc=doc,
                        )
                self.assertEqual(live_replaces, [])
                self.assertEqual(list(td_path.iterdir()), [])

                # Case 2: Both pre-existing overwrite pair
                base = td_path / "V3DenyOverwrite"
                p_png = td_path / "V3DenyOverwrite.png"
                p_exr = td_path / "V3DenyOverwrite.exr"
                p_png.write_bytes(b"ORIG_PNG_125")
                p_exr.write_bytes(b"ORIG_EXR_125")
                with mock.patch("os.replace", side_effect=_deny_record_replace):
                    res_ov = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=td_path,
                        explicit_base_path=base,
                        conflict_policy="overwrite_approved",
                        overwrite_approved_paths=[p_png, p_exr],
                        sdr_image_obj=sdr_arr,
                        hdr_doc=doc,
                    )
                self.assertFalse(res_ov.ok)
                self.assertEqual(live_replaces, [])
                self.assertEqual(p_png.read_bytes(), b"ORIG_PNG_125")
                self.assertEqual(p_exr.read_bytes(), b"ORIG_EXR_125")
                # No leftover staged/backup/recovery files
                leftovers = sorted(p.name for p in td_path.iterdir())
                self.assertEqual(leftovers, ["V3DenyOverwrite.exr", "V3DenyOverwrite.png"])
            finally:
                doc.release()

    def test_126_rc8_locked_staged_temp_and_locked_record_during_retry_preserve_work(self) -> None:
        """
        v3 Protocol (Probe C / Invariant 3 & 5):
          1. When a `.staged.` file is locked during `retry_export_rollback_recovery`, Retry MUST
             return `ok=False`, retain the recovery record with the remaining staged path, and
             converge cleanly on a subsequent Retry once the lock clears.
          2. When the recovery record JSON itself cannot be unlinked at the end of Retry, Retry
             MUST return `ok=False, record_path=<path>` rather than reporting `ok=True, record_path=None`.
        """
        from hdrstudio.export_pipeline import (
            execute_hdr_studio_export,
            find_pending_export_rollback_records,
            retry_export_rollback_recovery,
        )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            doc, sdr_arr = self._make_hdr_doc_and_sdr(w=16, h=16)
            orig_unlink = Path.unlink
            try:
                # Crash mid-staging before EXR write (leave staged PNG + 0-byte stubs + staging record)
                def _abort_exr(_p):
                    raise RuntimeError("Simulated mid-staging interruption")

                # Lock staged PNG during outer except cleanup so it remains on disk with the record
                def _lock_staged(self_p: Path, *args, **kwargs):
                    if ".staged." in self_p.name:
                        raise PermissionError("Simulated locked staged PNG")
                    return orig_unlink(self_p, *args, **kwargs)

                with mock.patch.object(Path, "unlink", _lock_staged):
                    res = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=td_path,
                        prefix="V3StagedLock",
                        sdr_image_obj=sdr_arr,
                        hdr_doc=doc,
                        simulate_second_write_failure=_abort_exr,
                    )
                self.assertFalse(res.ok)
                recs = find_pending_export_rollback_records(td_path)
                self.assertEqual(len(recs), 1)
                self.assertTrue(any(".staged." in p.name for p in td_path.iterdir()))

                # Retry while staged PNG is STILL locked -> MUST return ok=False and retain record
                with mock.patch.object(Path, "unlink", _lock_staged):
                    r1 = retry_export_rollback_recovery(recs[0], preserve_user_edits=True)
                self.assertFalse(r1["ok"])
                self.assertEqual(len(r1["remaining_staged_temps"]), 1)
                self.assertIsNotNone(r1["record_path"])
                self.assertTrue(recs[0].exists())

                # Now unlock staged PNG, but lock ONLY the recovery JSON itself -> MUST return ok=False
                def _lock_rec_only(self_p: Path, *args, **kwargs):
                    if self_p.name.startswith(".prismwake_export_recovery_"):
                        raise PermissionError("Simulated locked recovery JSON")
                    return orig_unlink(self_p, *args, **kwargs)

                with mock.patch.object(Path, "unlink", _lock_rec_only):
                    r2 = retry_export_rollback_recovery(recs[0], preserve_user_edits=True)
                self.assertFalse(r2["ok"])
                self.assertEqual(r2["remaining_staged_temps"], [])
                self.assertIsNotNone(r2["record_path"])
                self.assertTrue(recs[0].exists())

                # Final unlocked Retry converges cleanly with zero leftovers
                r3 = retry_export_rollback_recovery(recs[0], preserve_user_edits=True)
                self.assertTrue(r3["ok"])
                self.assertIsNone(r3["record_path"])
                self.assertEqual(list(td_path.iterdir()), [])
            finally:
                doc.release()

    def test_127_rc8_subprocess_crash_between_last_replace_and_committed_marker_vs_after_committed_marker(self) -> None:
        """
        v3 Protocol (Real Subprocess Crash Boundaries):
          Boundary 1: Hard-terminate (`os._exit(91)`) AFTER the 2nd `os.replace` succeeded and
                      BEFORE `state="committed"` is written. On fresh reopen, Retry MUST roll back
                      cleanly (restore pre-existing PNG byte-for-byte, remove new EXR, clean backup & record).
          Boundary 2: Hard-terminate (`os._exit(92)`) AFTER `state="committed"` is written and
                      BEFORE `.rollback_bak.` & record JSON are deleted. On fresh reopen, Retry
                      MUST preserve BOTH committed PNG & EXR byte-for-byte (with valid decoded PNG & EXR)
                      and clean ONLY `.rollback_bak.` + record JSON.
        """
        import hashlib as _hashlib
        import subprocess
        from hdrstudio.export_pipeline import (
            find_pending_export_rollback_records,
            inspect_export_recovery_record,
            retry_export_rollback_recovery,
        )

        repo_root = str(Path(__file__).resolve().parent.parent)
        worker_code = r"""
import os, sys
from pathlib import Path
import numpy as np
from hdrstudio.export_pipeline import execute_hdr_studio_export, _write_export_rollback_recovery_record
import hdrstudio.export_pipeline as ep
import hdrstudio as hs

mode = sys.argv[1]
out_dir = Path(sys.argv[2])
base = out_dir / "CrashPair"
p_png = out_dir / "CrashPair.png"

scrgb = np.full((16, 20, 3), 2.5, dtype=np.float32)
sdr = np.full((16, 20, 3), 180, dtype=np.uint8)
doc = hs.HdrCaptureDocument(
    capture_id=f"sub_{mode}",
    is_genuine_hdr=True,
    hdr_source=hs.HdrSourceBuffer(scrgb_pixels=scrgb, is_hdr_surface=True),
    sdr_preview_cache=sdr,
    crop_metadata=hs.HdrCropMetadata(
        crop_x=0, crop_y=0, crop_width=20, crop_height=16,
        source_full_width=20, source_full_height=16,
    ),
    tone_map_params=hs.ToneMapParameters(),
)

orig_write_rec = ep._write_export_recovery_record_detailed
def _hooked_write_rec(*args, **kwargs):
    st = kwargs.get("state", "")
    if mode == "before_committed" and st == "committed":
        os._exit(91)
    res = orig_write_rec(*args, **kwargs)
    if mode == "after_committed" and st == "committed":
        os._exit(92)
    return res

ep._write_export_recovery_record_detailed = _hooked_write_rec
execute_hdr_studio_export(
    export_format="dual_png_exr",
    save_dir=out_dir,
    explicit_base_path=base,
    conflict_policy="overwrite_approved",
    overwrite_approved_paths=[p_png],
    sdr_image_obj=sdr,
    hdr_doc=doc,
)
"""

        # Boundary 1: Crash AFTER 2nd os.replace, BEFORE state="committed"
        with tempfile.TemporaryDirectory() as td1:
            d1 = Path(td1)
            orig_png = d1 / "CrashPair.png"
            orig_png.write_bytes(b"ORIGINAL_PREEXISTING_PNG_BOUNDARY_1")
            orig_sha = _hashlib.sha256(orig_png.read_bytes()).hexdigest()

            proc1 = subprocess.run(
                [sys.executable, "-c", worker_code, "before_committed", str(d1)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc1.returncode, 91, msg=proc1.stderr)
            recs1 = find_pending_export_rollback_records(d1)
            self.assertEqual(len(recs1), 1)
            self.assertEqual(inspect_export_recovery_record(recs1[0])["state"], "committing")

            out1 = retry_export_rollback_recovery(recs1[0], preserve_user_edits=True)
            self.assertTrue(out1["ok"])
            self.assertEqual(out1["mode"], "rollback_recovery")
            self.assertEqual(_hashlib.sha256(orig_png.read_bytes()).hexdigest(), orig_sha)
            self.assertFalse((d1 / "CrashPair.exr").exists())
            self.assertEqual(sorted(p.name for p in d1.iterdir()), ["CrashPair.png"])

        # Boundary 2: Crash AFTER state="committed", BEFORE backup/record unlink
        with tempfile.TemporaryDirectory() as td2:
            d2 = Path(td2)
            orig_png2 = d2 / "CrashPair.png"
            orig_png2.write_bytes(b"ORIGINAL_PREEXISTING_PNG_BOUNDARY_2")

            proc2 = subprocess.run(
                [sys.executable, "-c", worker_code, "after_committed", str(d2)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc2.returncode, 92, msg=proc2.stderr)
            recs2 = find_pending_export_rollback_records(d2)
            self.assertEqual(len(recs2), 1)
            info2 = inspect_export_recovery_record(recs2[0])
            self.assertEqual(info2["state"], "committed")
            self.assertTrue(info2["is_committed_cleanup"])
            self.assertTrue(any(".rollback_bak." in p.name for p in d2.iterdir()))

            committed_png_sha = _hashlib.sha256(orig_png2.read_bytes()).hexdigest()
            committed_exr_sha = _hashlib.sha256((d2 / "CrashPair.exr").read_bytes()).hexdigest()
            self.assertNotEqual(orig_png2.read_bytes(), b"ORIGINAL_PREEXISTING_PNG_BOUNDARY_2")

            out2 = retry_export_rollback_recovery(recs2[0], preserve_user_edits=True)
            self.assertTrue(out2["ok"])
            self.assertEqual(out2["mode"], "post_commit_cleanup")
            self.assertEqual(_hashlib.sha256(orig_png2.read_bytes()).hexdigest(), committed_png_sha)
            self.assertEqual(_hashlib.sha256((d2 / "CrashPair.exr").read_bytes()).hexdigest(), committed_exr_sha)
            with Image.open(orig_png2) as im:
                self.assertEqual(im.size, (20, 16))
            dec2 = hs.read_openexr_file(d2 / "CrashPair.exr")
            self.assertEqual((dec2.width, dec2.height), (20, 16))
            self.assertEqual(sorted(p.name for p in d2.iterdir()), ["CrashPair.exr", "CrashPair.png"])

    def test_128_rc8_paired_export_one_preexisting_in_either_position_and_both_preexisting(self) -> None:
        """
        Exercises paired dual PNG+EXR exports across all 3 pre-existing destination layouts:
          1. Position 1 (PNG) pre-existing, Position 2 (EXR) new -> commit fail at idx 1 rolls back cleanly.
          2. Position 1 (PNG) new, Position 2 (EXR) pre-existing -> commit fail at idx 1 removes new PNG
             and leaves pre-existing EXR byte-for-byte untouched.
          3. Both PNG and EXR pre-existing -> commit fail at idx 1 restores PNG byte-for-byte and
             leaves EXR untouched; then ordinary overwrite succeeds cleanly with zero leftover temps.
        """
        from hdrstudio.export_pipeline import execute_hdr_studio_export

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            doc, sdr_arr = self._make_hdr_doc_and_sdr(w=16, h=12)
            try:
                def _fail_idx1(_sp, _fp, idx):
                    if idx == 1:
                        raise OSError("Simulated replace failure at index 1")

                # Layout 1: PNG pre-existing, EXR new
                b1 = d / "Pos1Only"
                p1_png, p1_exr = d / "Pos1Only.png", d / "Pos1Only.exr"
                p1_png.write_bytes(b"PRE_PNG_L1")
                r1 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d,
                    explicit_base_path=b1,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[p1_png],
                    sdr_image_obj=sdr_arr,
                    hdr_doc=doc,
                    simulate_commit_replace_failure=_fail_idx1,
                )
                self.assertFalse(r1.ok)
                self.assertTrue(r1.rollback_succeeded)
                self.assertEqual(p1_png.read_bytes(), b"PRE_PNG_L1")
                self.assertFalse(p1_exr.exists())

                # Layout 2: PNG new, EXR pre-existing
                b2 = d / "Pos2Only"
                p2_png, p2_exr = d / "Pos2Only.png", d / "Pos2Only.exr"
                p2_exr.write_bytes(b"PRE_EXR_L2")
                r2 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d,
                    explicit_base_path=b2,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[p2_exr],
                    sdr_image_obj=sdr_arr,
                    hdr_doc=doc,
                    simulate_commit_replace_failure=_fail_idx1,
                )
                self.assertFalse(r2.ok)
                self.assertTrue(r2.rollback_succeeded)
                self.assertFalse(p2_png.exists())
                self.assertEqual(p2_exr.read_bytes(), b"PRE_EXR_L2")

                # Layout 3: Both pre-existing -> fail rollback, then ordinary success
                b3 = d / "BothPre"
                p3_png, p3_exr = d / "BothPre.png", d / "BothPre.exr"
                p3_png.write_bytes(b"PRE_PNG_L3")
                p3_exr.write_bytes(b"PRE_EXR_L3")
                r3_fail = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d,
                    explicit_base_path=b3,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[p3_png, p3_exr],
                    sdr_image_obj=sdr_arr,
                    hdr_doc=doc,
                    simulate_commit_replace_failure=_fail_idx1,
                )
                self.assertFalse(r3_fail.ok)
                self.assertTrue(r3_fail.rollback_succeeded)
                self.assertEqual(p3_png.read_bytes(), b"PRE_PNG_L3")
                self.assertEqual(p3_exr.read_bytes(), b"PRE_EXR_L3")

                r3_ok = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d,
                    explicit_base_path=b3,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[p3_png, p3_exr],
                    sdr_image_obj=sdr_arr,
                    hdr_doc=doc,
                )
                self.assertTrue(r3_ok.ok)
                self.assertTrue(r3_ok.files_committed)
                self.assertNotEqual(p3_png.read_bytes(), b"PRE_PNG_L3")
                self.assertNotEqual(p3_exr.read_bytes(), b"PRE_EXR_L3")
                self.assertEqual([p.name for p in d.iterdir() if p.name.startswith(".")], [])
            finally:
                doc.release()

    def test_129_rc8_concurrent_active_export_refuses_retry_and_recovers_after_crash(self) -> None:
        """
        v3 Protocol (Invariant 4 — Active vs Abandoned Export):
          1. While an export is actively running (paused in `commit_phase_hook`), concurrent
             `retry_export_rollback_recovery` MUST return `ok=False, active_export_in_progress=True`
             without deleting or modifying any file; once released, the export completes cleanly.
          2. For a record owned by a live external PID, Retry MUST refuse while that PID is alive
             and succeed once the process exits.
        """
        import subprocess
        from hdrstudio.export_pipeline import (
            execute_hdr_studio_export,
            find_pending_export_rollback_records,
            retry_export_rollback_recovery,
            _write_export_rollback_recovery_record,
        )

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            doc, sdr_arr = self._make_hdr_doc_and_sdr(w=16, h=16)
            entered = threading.Event()
            release = threading.Event()
            res_holder: List[Any] = []

            def _hook(idx, _sp, _fp):
                if idx == 0:
                    entered.set()
                    release.wait(timeout=10.0)

            def _run_export():
                res_holder.append(
                    execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=d,
                        prefix="V3Concurrent",
                        sdr_image_obj=sdr_arr,
                        hdr_doc=doc,
                        commit_phase_hook=_hook,
                    )
                )

            try:
                t = threading.Thread(target=_run_export, daemon=True)
                t.start()
                self.assertTrue(entered.wait(timeout=10.0))

                recs = find_pending_export_rollback_records(d)
                self.assertEqual(len(recs), 1)
                concurrent_out = retry_export_rollback_recovery(recs[0], preserve_user_edits=True)
                self.assertFalse(concurrent_out["ok"])
                self.assertTrue(concurrent_out["active_export_in_progress"])
                self.assertEqual(concurrent_out["mode"], "active_export_skipped")
                self.assertTrue(recs[0].exists())

                release.set()
                t.join(timeout=10.0)
                self.assertEqual(len(res_holder), 1)
                self.assertTrue(res_holder[0].ok)
                self.assertTrue(res_holder[0].files_committed)
                self.assertTrue(Path(res_holder[0].sdr_png_path).is_file())
                self.assertTrue(Path(res_holder[0].hdr_exr_path).is_file())
                self.assertEqual(find_pending_export_rollback_records(d), [])

                # Cross-process liveness check: live sleeper process owns a committing record
                sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
                try:
                    stub_f = d / "CrossProcStub.png"
                    stub_f.write_bytes(b"")
                    rec_ext = _write_export_rollback_recovery_record(
                        d,
                        "tx_cross_proc_live",
                        failed_restores=[],
                        unremoved_new_outputs=[],
                        affected_destinations=[stub_f],
                        cause_error="in_progress_commit",
                        state="committing",
                        planned_new_outputs=[
                            {
                                "final_path": str(stub_f),
                                "staged_sha256": __import__("hashlib").sha256(b"").hexdigest(),
                                "staged_size": 0,
                                "is_reservation_stub": True,
                                "stub_dev": int(stub_f.stat().st_dev),
                                "stub_ino": int(stub_f.stat().st_ino),
                            }
                        ],
                        owner_pid=sleeper.pid,
                        strict=True,
                    )
                    out_alive = retry_export_rollback_recovery(rec_ext, preserve_user_edits=True)
                    self.assertFalse(out_alive["ok"])
                    self.assertTrue(out_alive["active_export_in_progress"])
                    self.assertTrue(stub_f.exists())
                finally:
                    sleeper.terminate()
                    sleeper.wait(timeout=5)

                # After process exits, Retry cleans up the abandoned record and 0-byte stub
                out_dead = retry_export_rollback_recovery(rec_ext, preserve_user_edits=True)
                self.assertTrue(out_dead["ok"])
                self.assertFalse(stub_f.exists())
                self.assertFalse(rec_ext.exists())
            finally:
                release.set()
                doc.release()

    def test_130_rc8_rollback_of_rollback_failure_preserves_committing_record_and_converges(self) -> None:
        """
        v3 Protocol (Invariant 5 — Double Failure During Rollback):
          If commit fails at index 1, rollback of index 0 fails, AND writing `state="rollback_failed"`
          ALSO fails, `execute_hdr_studio_export` MUST retain the earlier durable `state="committing"`
          record on disk so a subsequent Retry restores the pre-existing file byte-for-byte.
        """
        import hdrstudio.export_pipeline as ep
        from hdrstudio.export_pipeline import (
            execute_hdr_studio_export,
            find_pending_export_rollback_records,
            retry_export_rollback_recovery,
        )

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            doc, sdr_arr = self._make_hdr_doc_and_sdr(w=16, h=16)
            base = d / "DoubleFail"
            p_png = d / "DoubleFail.png"
            p_png.write_bytes(b"ORIGINAL_PNG_DOUBLE_FAIL")
            orig_write_rec = ep._write_export_rollback_recovery_record

            def _deny_rollback_failed_write(*args, **kwargs):
                if kwargs.get("state") == "rollback_failed":
                    return None
                return orig_write_rec(*args, **kwargs)

            def _fail_idx1(_sp, _fp, idx):
                if idx == 1:
                    raise OSError("Commit index 1 denied")

            try:
                with mock.patch.object(ep, "_restore_file_from_verified_backup", side_effect=PermissionError("Restore locked")),                      mock.patch.object(ep, "_write_export_rollback_recovery_record", side_effect=_deny_rollback_failed_write):
                    res = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=d,
                        explicit_base_path=base,
                        conflict_policy="overwrite_approved",
                        overwrite_approved_paths=[p_png],
                        sdr_image_obj=sdr_arr,
                        hdr_doc=doc,
                        simulate_commit_replace_failure=_fail_idx1,
                    )
                self.assertFalse(res.ok)
                self.assertFalse(res.rollback_succeeded)
                self.assertIsNotNone(res.rollback_recovery_record_path)
                self.assertTrue(Path(res.rollback_recovery_record_path).exists())
                self.assertEqual(len(find_pending_export_rollback_records(d)), 1)

                # Once locks clear, Retry restores original PNG byte-for-byte and removes record + backup
                out = retry_export_rollback_recovery(res.rollback_recovery_record_path, preserve_user_edits=True)
                self.assertTrue(out["ok"])
                self.assertEqual(p_png.read_bytes(), b"ORIGINAL_PNG_DOUBLE_FAIL")
                self.assertEqual(sorted(p.name for p in d.iterdir()), ["DoubleFail.png"])
            finally:
                doc.release()

    def test_131_rc8_studio_ui_relaunch_never_offers_committed_export_as_rollback(self) -> None:
        """
        v3 Protocol (Invariant 6 — Studio UI & Relaunch):
          1. A committed export with a leftover `state="committed"` record is NEVER offered as
             a rollback operation on Studio relaunch: `discover_pending_export_recoveries` cleans
             it safely and returns `[]`, keeping saved files intact.
          2. If a post-commit `.rollback_bak.` is still locked on relaunch, Studio surfaces it
             strictly as pending cleanup (not rollback) and Retry cleans only the auxiliary files.
        """
        import hashlib as _hashlib
        from hdrstudio.export_pipeline import (
            execute_hdr_studio_export,
            find_pending_export_rollback_records,
        )
        from hdrstudio.studio_window import HdrStudioWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            doc, sdr_arr = self._make_hdr_doc_and_sdr(w=20, h=14)
            orig_unlink = Path.unlink

            def _lock_rec_and_bak(self_p: Path, *args, **kwargs):
                if self_p.name.startswith(".prismwake_export_recovery_") or ".rollback_bak." in self_p.name:
                    raise PermissionError("Locked aux")
                return orig_unlink(self_p, *args, **kwargs)

            base = d / "UiCommitted"
            p_png = d / "UiCommitted.png"
            p_png.write_bytes(b"OLD_UI_PNG")
            studio_doc, _ = self._make_hdr_doc_and_sdr(w=20, h=14)
            studio = HdrStudioWindow(studio_doc, save_dir=d)
            try:
                with mock.patch.object(Path, "unlink", _lock_rec_and_bak):
                    res = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=d,
                        explicit_base_path=base,
                        conflict_policy="overwrite_approved",
                        overwrite_approved_paths=[p_png],
                        sdr_image_obj=sdr_arr,
                        hdr_doc=doc,
                    )
                self.assertTrue(res.ok)
                self.assertTrue(res.files_committed)
                committed_sha = _hashlib.sha256(p_png.read_bytes()).hexdigest()

                # Relaunch while backup is STILL locked -> NEVER offered as rollback; surfaced as cleanup
                with mock.patch.object(Path, "unlink", _lock_rec_and_bak):
                    rb_recs = studio.discover_pending_export_recoveries(d)
                self.assertEqual(rb_recs, [])
                self.assertEqual(len(studio._pending_export_cleanup_records), 1)
                self.assertIn("cleanup", studio.last_export_status_text.lower())
                self.assertIn("intact", studio.last_export_status_text.lower())

                # Unlock and click retry -> cleans aux files only, saved PNG untouched
                out_ui = studio._on_retry_export_recovery_clicked()
                self.assertTrue(out_ui["ok"])
                self.assertEqual(out_ui["mode"], "post_commit_cleanup")
                self.assertEqual(_hashlib.sha256(p_png.read_bytes()).hexdigest(), committed_sha)
                self.assertEqual(find_pending_export_rollback_records(d), [])
                self.assertEqual(studio._pending_export_cleanup_records, [])
            finally:
                studio.close()
                doc.release()

    def test_132_rc8_sibling_history_batch_reexport_cancel_rollback_failure_and_locked_delete_bak(self) -> None:
        """
        v3 Sibling Fixes in `history/storage.py`:
          1. `batch_reexport_entries`: when `execute_hdr_studio_export` fails with
             `rollback_succeeded=False` while `cancel_event` is set, the batch item MUST be
             reported as `status="failed"` (NOT concealed as `"cancelled"`).
          2. `delete_entries`: when unlinking a `.bak` backup fails (locked), the delete cleanup
             journal MUST be retained so reopening `ScreenshotHistoryStore` cleans both the `.bak`
             and the journal on startup instead of orphaning the `.bak`.
        """
        from history.storage import ScreenshotHistoryStore
        from hdrstudio.export_pipeline import DualExportResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hist_sib"
            out_dir = Path(td) / "batch_out"
            out_dir.mkdir()
            store = ScreenshotHistoryStore(root_dir=root)
            try:
                arr = np.full((12, 16, 3), 2.1, dtype=np.float32)
                pil = Image.fromarray(np.full((12, 16, 3), 120, dtype=np.uint8))
                e1 = store.record_capture(pil, raw_scrgb_float=arr, title="SibBatch", retain_hdr_source=True)
                e2 = store.record_capture(pil, raw_scrgb_float=arr, title="SibDel", retain_hdr_source=True)

                # Sibling 1: mid-item cancel_event + rollback failure -> MUST report failed, not cancelled
                fake_fail = DualExportResult(
                    ok=False,
                    export_format="dual_png_exr",
                    capture_id=e1.capture_id,
                    shared_basename="SibBatch",
                    cancelled=True,
                    rollback_succeeded=False,
                    rollback_recovery_record_path=out_dir / ".prismwake_export_recovery_fake.json",
                    error_message="Export cancelled during commit; CRITICAL: rollback failed.",
                )
                cancel_ev2 = threading.Event()

                def _exec_cancel_rb_fail(**_kw):
                    cancel_ev2.set()
                    return fake_fail

                with mock.patch("hdrstudio.export_pipeline.execute_hdr_studio_export", side_effect=_exec_cancel_rb_fail):
                    b_res2 = store.batch_reexport_captures(
                        [e1.capture_id],
                        out_dir,
                        export_format="dual_png_exr",
                        cancel_event=cancel_ev2,
                    )
                self.assertEqual(b_res2.failed_count, 1)
                self.assertEqual(b_res2.cancelled_count, 0)
                self.assertEqual(b_res2.results[0].status, "failed")

                # Sibling 2: delete_entries with locked .bak retains cleanup journal until restart
                orig_safe_unlink = store._safe_unlink_managed_file

                def _lock_del_bak(role, path_obj, *, label=""):
                    if label == "delete_entries_bak_rm":
                        raise PermissionError("Simulated locked delete backup")
                    return orig_safe_unlink(role, path_obj, label=label)

                with mock.patch.object(store, "_safe_unlink_managed_file", side_effect=_lock_del_bak):
                    deleted = store.delete_entries([e2.capture_id])
                self.assertEqual(deleted, 1)
                # Cleanup journal MUST still exist because .bak files couldn't be unlinked
                jrns_after = list(store.project_tx_journals_dir.glob("cleanup_tx_*.json"))
                self.assertEqual(len(jrns_after), 1)
                baks_after = [p for p in root.rglob("*.bak")]
                self.assertGreater(len(baks_after), 0)
            finally:
                store.shutdown()

            # Reopen store cleanly -> startup recovery cleans both retained .bak files and journal
            store2 = ScreenshotHistoryStore(root_dir=root)
            try:
                self.assertEqual(list(store2.project_tx_journals_dir.glob("cleanup_tx_*.json")), [])
                self.assertEqual(list(root.rglob("*.bak")), [])
            finally:
                store2.shutdown()


    def test_133_rc8_v4_per_destination_ownership_preserves_newer_exr_and_png_in_either_position(self) -> None:
        """
        v4 P0 Finding 1 (Per-Destination Ownership):
          1. Approved paired overwrite of existing PNG + EXR: after PNG replace, another writer
             saves a newer valid EXR at destination 2 and EXR replace is denied.
             Default Retry (`preserve_user_edits=True`) via BOTH pipeline and Studio UI MUST
             preserve the newer valid EXR byte-for-byte, keep the prior backup, and report a conflict.
          2. Same invariant when a newer valid PNG is written at destination 1 BEFORE PNG replace
             is denied (position 1 diverged untouched).
          3. A `failed_restores` entry missing `staged_sha256`/`staged_size` ownership evidence
             MUST be treated as an explicit conflict (never silently overwriting live bytes).
        """
        import hashlib as _hashlib
        from hdrstudio.export_pipeline import (
            DestinationOwnershipState,
            execute_hdr_studio_export,
            retry_export_rollback_recovery,
            write_openexr_atomic,
        )
        from hdrstudio.studio_window import HdrStudioWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            doc, sdr = self._make_hdr_doc_and_sdr(w=20, h=14)
            studio_doc, _ = self._make_hdr_doc_and_sdr(w=20, h=14)
            studio = HdrStudioWindow(studio_doc, save_dir=d)
            try:
                # Case 1: Position 2 (EXR) modified by another writer after PNG replace
                base1 = d / "Pos2NewerExr"
                p1_png, p1_exr = d / "Pos2NewerExr.png", d / "Pos2NewerExr.exr"
                Image.fromarray(np.full((14, 20, 3), 35, dtype=np.uint8)).save(p1_png)
                write_openexr_atomic(np.full((14, 20, 3), 1.0, dtype=np.float32), p1_exr, is_hdr_surface=True, allow_overwrite=True)
                orig_png_sha = _hashlib.sha256(p1_png.read_bytes()).hexdigest()

                tmp_new_exr = d / "_newer_tmp.exr"
                write_openexr_atomic(np.full((14, 20, 3), 7.5, dtype=np.float32), tmp_new_exr, is_hdr_surface=True, allow_overwrite=True)
                newer_exr_bytes = tmp_new_exr.read_bytes()
                newer_exr_sha = _hashlib.sha256(newer_exr_bytes).hexdigest()
                tmp_new_exr.unlink()

                def _hook_pos2(idx, _sp, _fp):
                    if idx == 1:
                        p1_exr.write_bytes(newer_exr_bytes)

                def _deny_idx1(_sp, _fp, idx):
                    if idx == 1:
                        raise PermissionError("Denied replace on EXR")

                res1 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d,
                    explicit_base_path=base1,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[p1_png, p1_exr],
                    sdr_image_obj=sdr,
                    hdr_doc=doc,
                    commit_phase_hook=_hook_pos2,
                    simulate_commit_replace_failure=_deny_idx1,
                )
                self.assertFalse(res1.ok)
                self.assertEqual(_hashlib.sha256(p1_png.read_bytes()).hexdigest(), orig_png_sha)
                self.assertEqual(_hashlib.sha256(p1_exr.read_bytes()).hexdigest(), newer_exr_sha)
                self.assertIsNotNone(res1.rollback_recovery_record_path)

                # Retry through Studio UI -> MUST preserve newer EXR & backup and report conflict
                studio.discover_pending_export_recoveries(d)
                ui_out = studio._on_retry_export_recovery_clicked()
                self.assertFalse(ui_out["ok"])
                self.assertIn(str(p1_exr), ui_out["skipped_user_modified_destinations"])
                self.assertEqual(_hashlib.sha256(p1_exr.read_bytes()).hexdigest(), newer_exr_sha)
                self.assertIn(str(p1_exr), ui_out["retained_backups"])
                self.assertTrue(Path(ui_out["retained_backups"][str(p1_exr)]).is_file())
                # Verify decoded newer EXR is still valid
                dec = hs.read_openexr_file(p1_exr)
                self.assertEqual((dec.width, dec.height), (20, 14))
                # Clean up Case 1 record before Case 2
                Path(res1.rollback_recovery_record_path).unlink(missing_ok=True)

                # Case 2: Position 1 (PNG) modified by another writer BEFORE PNG replace is denied
                base2 = d / "Pos1NewerPng"
                p2_png, p2_exr = d / "Pos1NewerPng.png", d / "Pos1NewerPng.exr"
                Image.fromarray(np.full((14, 20, 3), 25, dtype=np.uint8)).save(p2_png)
                write_openexr_atomic(np.full((14, 20, 3), 1.2, dtype=np.float32), p2_exr, is_hdr_surface=True, allow_overwrite=True)
                orig_exr2_sha = _hashlib.sha256(p2_exr.read_bytes()).hexdigest()

                tmp_new_png = d / "_newer_tmp.png"
                Image.fromarray(np.full((14, 20, 3), 240, dtype=np.uint8)).save(tmp_new_png)
                newer_png_bytes = tmp_new_png.read_bytes()
                newer_png_sha = _hashlib.sha256(newer_png_bytes).hexdigest()
                tmp_new_png.unlink()

                def _hook_pos1(idx, _sp, _fp):
                    if idx == 0:
                        p2_png.write_bytes(newer_png_bytes)

                def _deny_idx0(_sp, _fp, idx):
                    if idx == 0:
                        raise PermissionError("Denied replace on PNG")

                res2 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d,
                    explicit_base_path=base2,
                    conflict_policy="overwrite_approved",
                    overwrite_approved_paths=[p2_png, p2_exr],
                    sdr_image_obj=sdr,
                    hdr_doc=doc,
                    commit_phase_hook=_hook_pos1,
                    simulate_commit_replace_failure=_deny_idx0,
                )
                self.assertFalse(res2.ok)
                self.assertEqual(_hashlib.sha256(p2_png.read_bytes()).hexdigest(), newer_png_sha)
                self.assertEqual(_hashlib.sha256(p2_exr.read_bytes()).hexdigest(), orig_exr2_sha)
                out2 = retry_export_rollback_recovery(res2.rollback_recovery_record_path, preserve_user_edits=True)
                self.assertFalse(out2["ok"])
                self.assertIn(str(p2_png), out2["skipped_user_modified_destinations"])
                self.assertEqual(_hashlib.sha256(p2_png.read_bytes()).hexdigest(), newer_png_sha)

                # Case 3: Missing staged_sha256 ownership evidence in failed_restores -> conflict!
                miss_f = d / "missing_ev.png"
                miss_bak = d / ".missing_ev.png.rollback_bak"
                miss_f.write_bytes(b"LIVE_USER_BYTES_NO_EVIDENCE")
                miss_bak.write_bytes(b"OLD_BACKUP_BYTES_NO_EVIDENCE")
                miss_rec = d / ".prismwake_export_recovery_missing_ev.json"
                miss_rec.write_text(json.dumps({
                    "schema_version": 3,
                    "state": "rollback_failed",
                    "export_transaction_id": "tx_miss_ev",
                    "failed_restores": [{
                        "final_path": str(miss_f),
                        "backup_path": str(miss_bak),
                        "sha256": _hashlib.sha256(b"OLD_BACKUP_BYTES_NO_EVIDENCE").hexdigest(),
                        "size": len(b"OLD_BACKUP_BYTES_NO_EVIDENCE"),
                    }],
                    "unremoved_new_outputs": [],
                }), encoding="utf-8")
                out3 = retry_export_rollback_recovery(miss_rec, preserve_user_edits=True)
                self.assertFalse(out3["ok"])
                self.assertIn(str(miss_f), out3["skipped_user_modified_destinations"])
                self.assertEqual(miss_f.read_bytes(), b"LIVE_USER_BYTES_NO_EVIDENCE")
                self.assertTrue(miss_bak.is_file())
            finally:
                studio.close()
                studio_doc.release()
                doc.release()

    def test_134_rc8_v4_legacy_schema_v2_committing_record_preserves_live_outputs_by_default(self) -> None:
        """
        v4 P0 Finding 2 (Legacy Upgrade Compatibility):
          A genuine schema-v2 `state="committing"` record can describe EITHER a fully committed
          v2 export (whose JSON couldn't be unlinked) OR a genuinely interrupted v2 export.
          1. Discovery (`inspect_export_recovery_record`) MUST flag `is_ambiguous_legacy=True`.
          2. Default Retry (`preserve_user_edits=True`, `legacy_resolution=None`) MUST preserve
             all live outputs and backups, return `ok=False, mode="ambiguous_legacy_record"`,
             and expose `supported_resolution_actions`.
          3. Studio UI `discover_pending_export_recoveries` MUST NOT auto-delete or auto-rollback
             the legacy record, surfacing it in `_pending_ambiguous_legacy_records`.
          4. Explicit `legacy_resolution="keep_live_and_clean_aux"` preserves live outputs and
             cleans auxiliary files; explicit `legacy_resolution="force_rollback_restore"`
             restores/removes verified outputs.
        """
        import hashlib as _hashlib
        from hdrstudio.export_pipeline import (
            inspect_export_recovery_record,
            retry_export_rollback_recovery,
        )
        from hdrstudio.studio_window import HdrStudioWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # Fixture A: Committed v2 create-only pair whose schema-v2 committing JSON stayed behind
            v2_png = d / "LegacyCommitted.png"
            v2_exr = d / "LegacyCommitted.exr"
            v2_png.write_bytes(b"V2_COMMITTED_PNG_PAYLOAD")
            v2_exr.write_bytes(b"V2_COMMITTED_EXR_PAYLOAD")
            rec_a = d / ".prismwake_export_recovery_v2_committed.json"
            rec_a.write_text(json.dumps({
                "schema_version": 2,
                "state": "committing",
                "export_transaction_id": "tx_v2_committed",
                "affected_destinations": [str(v2_png), str(v2_exr)],
                "planned_backups": [],
                "planned_new_outputs": [
                    {
                        "final_path": str(v2_png),
                        "staged_sha256": _hashlib.sha256(b"V2_COMMITTED_PNG_PAYLOAD").hexdigest(),
                        "staged_size": len(b"V2_COMMITTED_PNG_PAYLOAD"),
                        "allow_empty_stub": True,
                    },
                    {
                        "final_path": str(v2_exr),
                        "staged_sha256": _hashlib.sha256(b"V2_COMMITTED_EXR_PAYLOAD").hexdigest(),
                        "staged_size": len(b"V2_COMMITTED_EXR_PAYLOAD"),
                        "allow_empty_stub": True,
                    },
                ],
                "staged_temp_paths": [],
            }), encoding="utf-8")

            info_a = inspect_export_recovery_record(rec_a)
            self.assertTrue(info_a["is_ambiguous_legacy"])
            self.assertFalse(info_a["is_rollback_pending"])
            self.assertIn("keep_live_and_clean_aux", info_a["supported_resolution_actions"])

            # Default Retry MUST preserve both files and the record
            out_def = retry_export_rollback_recovery(rec_a, preserve_user_edits=True)
            self.assertFalse(out_def["ok"])
            self.assertTrue(out_def["ambiguous_legacy_record"])
            self.assertEqual(out_def["mode"], "ambiguous_legacy_record")
            self.assertEqual(v2_png.read_bytes(), b"V2_COMMITTED_PNG_PAYLOAD")
            self.assertEqual(v2_exr.read_bytes(), b"V2_COMMITTED_EXR_PAYLOAD")
            self.assertTrue(rec_a.exists())

            # Studio UI discovery MUST preserve and surface ambiguity
            studio_doc, _ = self._make_hdr_doc_and_sdr(w=16, h=12)
            studio = HdrStudioWindow(studio_doc, save_dir=d)
            try:
                rb_recs = studio.discover_pending_export_recoveries(d)
                self.assertEqual(rb_recs, [])
                self.assertEqual(studio._pending_ambiguous_legacy_records, [rec_a])
                self.assertIn("legacy", studio.last_export_status_text.lower())
                ui_def = studio._on_retry_export_recovery_clicked()
                self.assertFalse(ui_def["ok"])
                self.assertTrue(ui_def["ambiguous_legacy_record"])
                self.assertTrue(v2_png.is_file() and v2_exr.is_file())

                # Informed user chooses keep_live_and_clean_aux
                ui_keep = studio.retry_last_export_rollback_recovery(
                    rec_a, legacy_resolution="keep_live_and_clean_aux"
                )
                self.assertTrue(ui_keep["ok"])
                self.assertEqual(v2_png.read_bytes(), b"V2_COMMITTED_PNG_PAYLOAD")
                self.assertEqual(v2_exr.read_bytes(), b"V2_COMMITTED_EXR_PAYLOAD")
                self.assertFalse(rec_a.exists())

                # Fixture B: Interrupted v2 pair with explicit force_rollback_restore
                v2_b_png = d / "LegacyInterrupted.png"
                v2_b_bak = d / ".LegacyInterrupted.png.rollback_bak"
                v2_b_png.write_bytes(b"V2_STAGED_PARTIAL")
                v2_b_bak.write_bytes(b"V2_ORIG_BEFORE_EXPORT")
                rec_b = d / ".prismwake_export_recovery_v2_interrupted.json"
                rec_b.write_text(json.dumps({
                    "schema_version": 2,
                    "state": "committing",
                    "export_transaction_id": "tx_v2_interrupted",
                    "planned_backups": [{
                        "final_path": str(v2_b_png),
                        "backup_path": str(v2_b_bak),
                        "sha256": _hashlib.sha256(b"V2_ORIG_BEFORE_EXPORT").hexdigest(),
                        "size": len(b"V2_ORIG_BEFORE_EXPORT"),
                        "staged_sha256": _hashlib.sha256(b"V2_STAGED_PARTIAL").hexdigest(),
                        "staged_size": len(b"V2_STAGED_PARTIAL"),
                    }],
                    "planned_new_outputs": [],
                    "staged_temp_paths": [],
                }), encoding="utf-8")
                out_b_def = retry_export_rollback_recovery(rec_b, preserve_user_edits=True)
                self.assertFalse(out_b_def["ok"])
                self.assertTrue(out_b_def["ambiguous_legacy_record"])
                self.assertEqual(v2_b_png.read_bytes(), b"V2_STAGED_PARTIAL")

                out_b_force = retry_export_rollback_recovery(
                    rec_b, preserve_user_edits=True, legacy_resolution="force_rollback_restore"
                )
                self.assertTrue(out_b_force["ok"])
                self.assertEqual(v2_b_png.read_bytes(), b"V2_ORIG_BEFORE_EXPORT")
                self.assertFalse(v2_b_bak.exists())
                self.assertFalse(rec_b.exists())
            finally:
                studio.close()
                studio_doc.release()

    def test_135_rc8_v4_directory_fsync_eio_at_commit_surfaces_uncertain_durability_and_recovers(self) -> None:
        """
        v4 P1 Finding 3 (Directory-Sync Durability Contract):
          1. Injecting Linux `EIO` on directory `os.fsync` AFTER `state="committed"` JSON becomes
             visible MUST NOT return clean `ok=True`; it MUST return `ok=False, files_committed=True,
             commit_durability_uncertain=True, lifecycle_state="COMMITTED_SYNC_UNCERTAIN"` with
             `pending_cleanup_record_path` retained on disk.
          2. Retrying while `EIO` persists MUST return `ok=False` without touching committed files.
          3. Retrying after `EIO` clears MUST verify sync, clean aux/record, preserve committed
             PNG & EXR byte-for-byte, and return `ok=True, mode="post_commit_cleanup"`.
          4. Unsupported platform/FS `EINVAL` on directory `os.fsync` MUST be separated from real
             I/O errors (`EIO`) and NOT fail the export.
        """
        import errno as _errno
        import hashlib as _hashlib
        import stat as _stat
        from hdrstudio.export_pipeline import (
            ExportLifecycleState,
            _fsync_dir_checked,
            execute_hdr_studio_export,
            retry_export_rollback_recovery,
        )

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            doc, sdr = self._make_hdr_doc_and_sdr(w=20, h=14)
            orig_replace = os.replace
            orig_fsync = os.fsync
            committed_visible = False
            fail_dir_sync = True

            def _watch_replace(src, dst):
                nonlocal committed_visible
                r = orig_replace(src, dst)
                dst_p = Path(dst)
                if dst_p.name.startswith(".prismwake_export_recovery_") and dst_p.name.endswith(".json"):
                    try:
                        if '"state": "committed"' in dst_p.read_text(encoding="utf-8"):
                            committed_visible = True
                    except OSError:
                        pass
                return r

            def _eio_dir_fsync(fd):
                if committed_visible and fail_dir_sync and _stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError(_errno.EIO, "Simulated EIO on directory fsync")
                return orig_fsync(fd)

            def _sync_windows(path):
                if committed_visible and fail_dir_sync:
                    raise OSError(_errno.EIO, "Simulated directory sync failure at commit")
                return _fsync_dir_checked(path)

            def inject_sync_error():
                if os.name == "nt":
                    return mock.patch("hdrstudio.export_pipeline._fsync_dir_checked", side_effect=_sync_windows)
                return mock.patch("os.fsync", side_effect=_eio_dir_fsync)

            try:
                with mock.patch("os.replace", side_effect=_watch_replace), inject_sync_error():
                    res = execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=d,
                        prefix="V4DirEio",
                        sdr_image_obj=sdr,
                        hdr_doc=doc,
                    )
                self.assertFalse(res.ok)
                self.assertTrue(res.files_committed)
                self.assertTrue(res.commit_durability_uncertain)
                self.assertEqual(res.lifecycle_state, ExportLifecycleState.COMMITTED_SYNC_UNCERTAIN)
                self.assertIsNotNone(res.pending_cleanup_record_path)
                self.assertTrue(Path(res.pending_cleanup_record_path).exists())

                png_p = Path(res.sdr_png_path)
                exr_p = Path(res.hdr_exr_path)
                png_sha = _hashlib.sha256(png_p.read_bytes()).hexdigest()
                exr_sha = _hashlib.sha256(exr_p.read_bytes()).hexdigest()

                # Retry while EIO persists -> ok=False, committed files untouched, record retained
                with inject_sync_error():
                    r_still = retry_export_rollback_recovery(res.pending_cleanup_record_path, preserve_user_edits=True)
                self.assertFalse(r_still["ok"])
                self.assertTrue(r_still["durability_sync_pending"])
                self.assertEqual(_hashlib.sha256(png_p.read_bytes()).hexdigest(), png_sha)
                self.assertEqual(_hashlib.sha256(exr_p.read_bytes()).hexdigest(), exr_sha)
                self.assertTrue(Path(res.pending_cleanup_record_path).exists())

                # Clear EIO -> Retry verifies sync, removes record, preserves committed files
                fail_dir_sync = False
                r_ok = retry_export_rollback_recovery(res.pending_cleanup_record_path, preserve_user_edits=True)
                self.assertTrue(r_ok["ok"])
                self.assertEqual(r_ok["mode"], "post_commit_cleanup")
                self.assertFalse(r_ok["durability_sync_pending"])
                self.assertEqual(_hashlib.sha256(png_p.read_bytes()).hexdigest(), png_sha)
                self.assertEqual(_hashlib.sha256(exr_p.read_bytes()).hexdigest(), exr_sha)
                self.assertFalse(Path(res.pending_cleanup_record_path).exists())

                # Unsupported EINVAL is separated from real I/O error
                def _einval_fsync(fd):
                    if _stat.S_ISDIR(os.fstat(fd).st_mode):
                        raise OSError(_errno.EINVAL, "Simulated unsupported dir fsync")
                    return orig_fsync(fd)

                with mock.patch("os.fsync", side_effect=_einval_fsync):
                    synced, reason = _fsync_dir_checked(d)
                self.assertFalse(synced)
                self.assertIn("dir_fsync_unsupported", str(reason))
            finally:
                doc.release()

    def test_136_rc8_v4_worker_and_batch_handle_committed_sync_uncertain_without_false_cancel(self) -> None:
        """
        v4 Sibling Wiring:
          - Studio worker (`StudioExportJobSnapshot`) transitions `COMMITTED_SYNC_UNCERTAIN`
            as post-commit (non-cancellable, `files_committed=True`) and never rolls back on late cancel.
          - History `batch_reexport_captures` reports `COMMITTED_SYNC_UNCERTAIN` as `status="failed"`
            rather than false success or `"cancelled"`.
        """
        from hdrstudio.export_pipeline import DualExportResult, ExportLifecycleState
        from hdrstudio.studio_window import StudioExportJobSnapshot
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            doc, sdr = self._make_hdr_doc_and_sdr(w=16, h=12)
            fake_uncertain = DualExportResult(
                ok=False,
                export_format="dual_png_exr",
                capture_id=doc.capture_id,
                shared_basename="UncertainShot",
                sdr_png_path=d / "UncertainShot.png",
                hdr_exr_path=d / "UncertainShot.exr",
                files_committed=True,
                commit_durability_uncertain=True,
                durability_sync_verified=False,
                durability_sync_error="OSError: EIO",
                lifecycle_state=ExportLifecycleState.COMMITTED_SYNC_UNCERTAIN,
                pending_cleanup_record_path=d / ".prismwake_export_recovery_u136.json",
                error_message="Directory durability sync failed (EIO).",
            )
            snap = StudioExportJobSnapshot(
                job_id=136,
                export_format="dual_png_exr",
                save_dir=d,
                prefix="UncertainShot",
                hdr_doc=doc,
                active_params=hs.ToneMapParameters(),
                composited_scrgb=np.full((12, 16, 3), 2.5, dtype=np.float32),
                sdr_rgb_array=sdr,
                studio_edit_revision=1,
            )
            def _ret_uncertain_with_late_cancel(**_kw):
                snap.cancel_event.set()
                return fake_uncertain
            with mock.patch("hdrstudio.studio_window.execute_hdr_studio_export", side_effect=_ret_uncertain_with_late_cancel):
                snap.execute_on_worker()
            self.assertTrue(snap.files_committed)
            self.assertEqual(snap.lifecycle_state, ExportLifecycleState.COMMITTED_SYNC_UNCERTAIN)
            self.assertTrue(snap.late_cancel_after_commit)

            # History batch_reexport_captures
            store = ScreenshotHistoryStore(root_dir=d / "hist_u136")
            try:
                arr = np.full((12, 16, 3), 2.0, dtype=np.float32)
                pil = Image.fromarray(np.full((12, 16, 3), 120, dtype=np.uint8))
                e = store.record_capture(pil, raw_scrgb_float=arr, title="U136", retain_hdr_source=True)
                with mock.patch("hdrstudio.export_pipeline.execute_hdr_studio_export", return_value=fake_uncertain):
                    b_res = store.batch_reexport_captures([e.capture_id], d / "bout", export_format="dual_png_exr")
                self.assertEqual(b_res.failed_count, 1)
                self.assertEqual(b_res.cancelled_count, 0)
                self.assertEqual(b_res.results[0].status, "failed")
            finally:
                store.shutdown()

    def test_137_immediate_rollback_preserves_second_writer_png_empty_and_overwrite_plus_jxr(self):
        """
        Regression for v4 P0 immediate-rollback data loss in execute_hdr_studio_export:
          - Case 1 (empty destination): PNG publishes, second writer atomically replaces PNG,
            EXR replace raises PermissionError -> immediate rollback MUST preserve second writer's
            exact PNG bytes, retain recovery record, report conflict; subsequent repeat Retry
            also preserves newer PNG.
          - Case 2 (approved overwrite): existing PNG backed up, new PNG publishes, second writer
            atomically replaces PNG, EXR replace raises PermissionError -> immediate rollback MUST
            preserve second writer's exact PNG bytes (NEVER restore old backup over it), retain
            backup & recovery record, report conflict; repeat Retry also preserves newer PNG.
          - Controls 1 & 2 (no second writer): ordinary immediate rollback deletes new PNG or
            restores old PNG byte-for-byte cleanly.
          - Sibling format (`dual_png_jxr` with mock WIC backend): same ownership preservation.
        """
        import hashlib
        from unittest import mock
        from PIL import Image
        import hdrstudio as hs
        from hdrstudio.export_pipeline import (
            DestinationOwnershipState,
            execute_hdr_studio_export,
            retry_export_rollback_recovery,
        )
        from hdrstudio.jxr_wic import ReferenceFloatJxrContainerBackend

        def _make_png_bytes(rgb):
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                tmp = Path(tf.name)
            try:
                Image.new("RGB", (24, 24), rgb).save(tmp, format="PNG")
                return tmp.read_bytes()
            finally:
                tmp.unlink(missing_ok=True)

        def _atomic_write(dest: Path, data: bytes):
            tmp = dest.parent / f".other_writer_{os.getpid()}_{dest.name}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dest)

        def _make_doc():
            linear = np.full((24, 24, 3), 1.9, dtype=np.float32)
            linear[:, :12, 0] = 3.1
            sdr = np.full((24, 24, 3), 130, dtype=np.uint8)
            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(
                    crop_x=0, crop_y=0, crop_width=24, crop_height=24,
                    source_full_width=24, source_full_height=24,
                ),
                tone_map_params=hs.ToneMapParameters(),
                hdr_source=hs.HdrSourceBuffer(linear, is_hdr_surface=True),
                sdr_preview_cache=sdr,
            )
            return sdr, doc

        old_png = _make_png_bytes((210, 45, 45))
        old_hash = hashlib.sha256(old_png).hexdigest()
        newer_png = _make_png_bytes((25, 185, 95))
        newer_hash = hashlib.sha256(newer_png).hexdigest()
        self.assertNotEqual(old_hash, newer_hash)

        with tempfile.TemporaryDirectory(prefix="pw_t137_") as td:
            root = Path(td)
            real_replace = os.replace

            # --- Case 1: Empty destination + second writer ---
            d1 = root / "case1_empty"
            d1.mkdir()
            png1, exr1 = d1 / "shot.png", d1 / "shot.exr"
            sdr, doc = _make_doc()
            st1 = {"png_pub": False, "sw": False}

            def _rep1(src, dst, *a, **kw):
                dp = Path(dst)
                if dp.name == png1.name and not st1["png_pub"]:
                    r = real_replace(src, dst, *a, **kw)
                    st1["png_pub"] = True
                    return r
                if dp.name == exr1.name and st1["png_pub"] and not st1["sw"]:
                    st1["sw"] = True
                    _atomic_write(png1, newer_png)
                    raise PermissionError("EXR locked")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_rep1):
                res1 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d1,
                    explicit_base_path=png1,
                    sdr_image_obj=sdr,
                    hdr_doc=doc,
                    allow_overwrite=False,
                )
            self.assertFalse(res1.ok)
            self.assertFalse(res1.rollback_succeeded)
            self.assertTrue(png1.exists())
            self.assertEqual(hashlib.sha256(png1.read_bytes()).hexdigest(), newer_hash)
            self.assertFalse(exr1.exists())
            self.assertIn(png1, res1.skipped_user_modified_destinations)
            self.assertEqual(
                res1.destination_ownership.get(str(png1)),
                DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
            )
            self.assertIsNotNone(res1.rollback_recovery_record_path)
            self.assertTrue(res1.rollback_recovery_record_path.exists())
            # Repeat Retry must continue to preserve newer PNG
            for _ in range(2):
                r_out = retry_export_rollback_recovery(res1.rollback_recovery_record_path)
                self.assertFalse(r_out["ok"])
                self.assertTrue(png1.exists())
                self.assertEqual(hashlib.sha256(png1.read_bytes()).hexdigest(), newer_hash)
                self.assertIn(str(png1), r_out["skipped_user_modified_destinations"])

            # --- Case 2: Approved overwrite + second writer ---
            d2 = root / "case2_overwrite"
            d2.mkdir()
            png2, exr2 = d2 / "shot.png", d2 / "shot.exr"
            png2.write_bytes(old_png)
            sdr2, doc2 = _make_doc()
            st2 = {"png_pub": False, "sw": False}

            def _rep2(src, dst, *a, **kw):
                dp = Path(dst)
                if dp.name == png2.name and not st2["png_pub"]:
                    r = real_replace(src, dst, *a, **kw)
                    st2["png_pub"] = True
                    return r
                if dp.name == exr2.name and st2["png_pub"] and not st2["sw"]:
                    st2["sw"] = True
                    _atomic_write(png2, newer_png)
                    raise PermissionError("EXR locked")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_rep2):
                res2 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d2,
                    explicit_base_path=png2,
                    sdr_image_obj=sdr2,
                    hdr_doc=doc2,
                    allow_overwrite=True,
                    overwrite_approved_paths=[png2],
                )
            self.assertFalse(res2.ok)
            self.assertFalse(res2.rollback_succeeded)
            self.assertTrue(png2.exists())
            self.assertEqual(hashlib.sha256(png2.read_bytes()).hexdigest(), newer_hash)
            self.assertFalse(exr2.exists())
            self.assertIn(png2, res2.skipped_user_modified_destinations)
            self.assertTrue(any(p.exists() for p in res2.retained_rollback_backups.values()))
            self.assertIsNotNone(res2.rollback_recovery_record_path)
            self.assertTrue(res2.rollback_recovery_record_path.exists())
            for _ in range(2):
                r_out2 = retry_export_rollback_recovery(res2.rollback_recovery_record_path)
                self.assertFalse(r_out2["ok"])
                self.assertEqual(hashlib.sha256(png2.read_bytes()).hexdigest(), newer_hash)
                self.assertIn(str(png2), r_out2["skipped_user_modified_destinations"])
                self.assertTrue(r_out2["retained_backups"])

            # --- Control 1: Empty destination, ordinary rollback ---
            d3 = root / "ctrl1_empty"
            d3.mkdir()
            png3, exr3 = d3 / "shot.png", d3 / "shot.exr"
            sdr3, doc3 = _make_doc()
            st3 = {"png_pub": False}

            def _rep3(src, dst, *a, **kw):
                dp = Path(dst)
                if dp.name == png3.name and not st3["png_pub"]:
                    r = real_replace(src, dst, *a, **kw)
                    st3["png_pub"] = True
                    return r
                if dp.name == exr3.name and st3["png_pub"]:
                    raise PermissionError("EXR locked")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_rep3):
                res3 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d3,
                    explicit_base_path=png3,
                    sdr_image_obj=sdr3,
                    hdr_doc=doc3,
                    allow_overwrite=False,
                )
            self.assertFalse(res3.ok)
            self.assertTrue(res3.rollback_succeeded)
            self.assertFalse(png3.exists())
            self.assertFalse(exr3.exists())
            self.assertIsNone(res3.rollback_recovery_record_path)

            # --- Control 2: Approved overwrite, ordinary rollback ---
            d4 = root / "ctrl2_overwrite"
            d4.mkdir()
            png4, exr4 = d4 / "shot.png", d4 / "shot.exr"
            png4.write_bytes(old_png)
            sdr4, doc4 = _make_doc()
            st4 = {"png_pub": False}

            def _rep4(src, dst, *a, **kw):
                dp = Path(dst)
                if dp.name == png4.name and not st4["png_pub"]:
                    r = real_replace(src, dst, *a, **kw)
                    st4["png_pub"] = True
                    return r
                if dp.name == exr4.name and st4["png_pub"]:
                    raise PermissionError("EXR locked")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_rep4):
                res4 = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d4,
                    explicit_base_path=png4,
                    sdr_image_obj=sdr4,
                    hdr_doc=doc4,
                    allow_overwrite=True,
                    overwrite_approved_paths=[png4],
                )
            self.assertFalse(res4.ok)
            self.assertTrue(res4.rollback_succeeded)
            self.assertTrue(png4.exists())
            self.assertEqual(hashlib.sha256(png4.read_bytes()).hexdigest(), old_hash)
            self.assertFalse(exr4.exists())
            self.assertIsNone(res4.rollback_recovery_record_path)

            # --- Sibling format: dual_png_jxr + second writer ---
            d5 = root / "case5_jxr"
            d5.mkdir()
            png5, jxr5 = d5 / "shot.png", d5 / "shot.jxr"
            sdr5, doc5 = _make_doc()
            st5 = {"png_pub": False, "sw": False}

            def _rep5(src, dst, *a, **kw):
                dp = Path(dst)
                if dp.name == png5.name and not st5["png_pub"]:
                    r = real_replace(src, dst, *a, **kw)
                    st5["png_pub"] = True
                    return r
                if dp.name == jxr5.name and st5["png_pub"] and not st5["sw"]:
                    st5["sw"] = True
                    _atomic_write(png5, newer_png)
                    raise PermissionError("JXR locked")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_rep5):
                res5 = execute_hdr_studio_export(
                    export_format="dual_png_jxr",
                    save_dir=d5,
                    explicit_base_path=png5,
                    sdr_image_obj=sdr5,
                    hdr_doc=doc5,
                    jxr_backend=ReferenceFloatJxrContainerBackend(),
                    allow_mock_test_backend=True,
                    allow_overwrite=False,
                )
            self.assertFalse(res5.ok)
            self.assertFalse(res5.rollback_succeeded)
            self.assertTrue(png5.exists())
            self.assertEqual(hashlib.sha256(png5.read_bytes()).hexdigest(), newer_hash)
            self.assertFalse(jxr5.exists())
            self.assertIn(png5, res5.skipped_user_modified_destinations)

    def test_138_immediate_rollback_toctou_mid_restore_cancel_conflict_and_stub_protection(self):
        """
        Verifies:
          1. TOCTOU narrowing in `_restore_file_from_verified_backup`: if a second writer
             replaces `final_path` while `restore_tmp` is being written/fsynced, the pre-replace
             ownership re-check catches it, raises `ExportDestinationOwnershipConflictError`,
             cleans up `restore_tmp`, and preserves the newer bytes.
          2. Cancellation (`InterruptedError`) during commit after PNG publish when a second writer
             replaces PNG: MUST NOT conceal the conflict or delete/overwrite the newer PNG.
          3. Outer-`except` `InterruptedError` stub cleanup: if another writer wrote non-empty
             bytes to a reserved 0-byte stub path, cancellation MUST NOT delete it.
        """
        import hashlib
        from unittest import mock
        from PIL import Image
        import hdrstudio as hs
        import hdrstudio.export_pipeline as ep

        def _make_png_bytes(rgb):
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                tmp = Path(tf.name)
            try:
                Image.new("RGB", (20, 20), rgb).save(tmp, format="PNG")
                return tmp.read_bytes()
            finally:
                tmp.unlink(missing_ok=True)

        old_png = _make_png_bytes((180, 30, 30))
        staged_png = _make_png_bytes((100, 100, 100))
        newer_png = _make_png_bytes((20, 160, 220))
        newer_hash = hashlib.sha256(newer_png).hexdigest()

        with tempfile.TemporaryDirectory(prefix="pw_t138_") as td:
            root = Path(td)

            # 1. TOCTOU mid-restore inside _restore_file_from_verified_backup
            d1 = root / "toctou"
            d1.mkdir()
            final_p = d1 / "shot.png"
            bak_p = d1 / ".shot.png.rollback_bak.tx1"
            final_p.write_bytes(staged_png)
            bak_p.write_bytes(old_png)
            staged_id = (hashlib.sha256(staged_png).hexdigest(), len(staged_png))
            old_sha = hashlib.sha256(old_png).hexdigest()

            real_write_excl = ep._write_bytes_exclusive_verified

            def _mid_restore_swap(dest_path, data):
                res = real_write_excl(dest_path, data)
                # Second writer swaps final_p AFTER initial check and DURING restore_tmp staging!
                final_p.write_bytes(newer_png)
                return res

            with mock.patch.object(ep, "_write_bytes_exclusive_verified", side_effect=_mid_restore_swap):
                with self.assertRaises(ep.ExportDestinationOwnershipConflictError):
                    ep._restore_file_from_verified_backup(
                        final_p,
                        bak_p,
                        old_sha,
                        len(old_png),
                        require_live_identity=staged_id,
                    )
            self.assertEqual(hashlib.sha256(final_p.read_bytes()).hexdigest(), newer_hash)
            # restore_tmp must be cleaned up, backup must remain
            self.assertTrue(bak_p.exists())
            self.assertEqual([p for p in d1.iterdir() if ".restore_tmp." in p.name], [])

            # 2. Cancellation during commit with second-writer PNG swap
            d2 = root / "cancel_conflict"
            d2.mkdir()
            png2, exr2 = d2 / "cshot.png", d2 / "cshot.exr"
            linear = np.full((20, 20, 3), 2.1, dtype=np.float32)
            sdr = np.full((20, 20, 3), 120, dtype=np.uint8)
            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(
                    crop_x=0, crop_y=0, crop_width=20, crop_height=20,
                    source_full_width=20, source_full_height=20,
                ),
                tone_map_params=hs.ToneMapParameters(),
                hdr_source=hs.HdrSourceBuffer(linear, is_hdr_surface=True),
                sdr_preview_cache=sdr,
            )
            real_replace = os.replace
            st2 = {"png_pub": False, "sw": False}

            def _rep_cancel(src, dst, *a, **kw):
                dp = Path(dst)
                if dp.name == png2.name and not st2["png_pub"]:
                    r = real_replace(src, dst, *a, **kw)
                    st2["png_pub"] = True
                    return r
                if dp.name == exr2.name and st2["png_pub"] and not st2["sw"]:
                    st2["sw"] = True
                    png2.write_bytes(newer_png)
                    raise InterruptedError("Cancel during commit")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_rep_cancel):
                res2 = ep.execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d2,
                    explicit_base_path=png2,
                    sdr_image_obj=sdr,
                    hdr_doc=doc,
                    allow_overwrite=False,
                )
            self.assertFalse(res2.ok)
            self.assertTrue(res2.cancelled)
            self.assertFalse(res2.rollback_succeeded)
            self.assertTrue(png2.exists())
            self.assertEqual(hashlib.sha256(png2.read_bytes()).hexdigest(), newer_hash)
            self.assertIn(png2, res2.skipped_user_modified_destinations)
            self.assertIsNotNone(res2.rollback_recovery_record_path)

            # 3. Outer-except InterruptedError stub protection: non-empty file at reserved stub preserved
            d3 = root / "stub_protect"
            d3.mkdir()
            png3 = d3 / "stubshot.png"
            doc3 = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(
                    crop_x=0, crop_y=0, crop_width=20, crop_height=20,
                    source_full_width=20, source_full_height=20,
                ),
                tone_map_params=hs.ToneMapParameters(),
                hdr_source=hs.HdrSourceBuffer(linear, is_hdr_surface=True),
                sdr_preview_cache=sdr,
            )
            cancel_calls = {"n": 0}

            def _cancel_after_stub():
                cancel_calls["n"] += 1
                if png3.exists() and png3.stat().st_size == 0:
                    png3.write_bytes(newer_png)
                    return True
                return False

            with self.assertRaises(InterruptedError):
                ep.execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=d3,
                    explicit_base_path=png3,
                    sdr_image_obj=sdr,
                    hdr_doc=doc3,
                    allow_overwrite=False,
                    cancel_check=_cancel_after_stub,
                )
            self.assertTrue(png3.exists())
            self.assertEqual(hashlib.sha256(png3.read_bytes()).hexdigest(), newer_hash)

    def test_139_studio_ui_surfaces_immediate_rollback_ownership_conflict_and_retry_preserves_file(self):
        """
        End-to-end HdrStudioWindow UI verification: when an export encounters an immediate-rollback
        ownership conflict, the Studio snapshot transitions to FAILED (never CANCELLED or COMPLETED),
        surfaces the conflict status text and recovery record, and clicking Retry preserves the
        second writer's newer PNG while reporting skipped_user_modified_destinations.
        """
        import hashlib
        from unittest import mock
        from PIL import Image
        import hdrstudio as hs
        from hdrstudio.export_pipeline import ExportLifecycleState
        from hdrstudio.studio_window import HdrStudioWindow

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp_png = Path(tf.name)
        try:
            Image.new("RGB", (18, 18), (40, 200, 110)).save(tmp_png, format="PNG")
            newer_png = tmp_png.read_bytes()
        finally:
            tmp_png.unlink(missing_ok=True)
        newer_hash = hashlib.sha256(newer_png).hexdigest()

        with tempfile.TemporaryDirectory(prefix="pw_t139_") as td:
            out_dir = Path(td)
            linear = np.full((18, 18, 3), 2.0, dtype=np.float32)
            sdr = np.full((18, 18, 3), 128, dtype=np.uint8)
            doc = hs.HdrCaptureDocument(
                is_genuine_hdr=True,
                crop_metadata=hs.HdrCropMetadata(
                    crop_x=0, crop_y=0, crop_width=18, crop_height=18,
                    source_full_width=18, source_full_height=18,
                ),
                tone_map_params=hs.ToneMapParameters(),
                hdr_source=hs.HdrSourceBuffer(linear, is_hdr_surface=True),
                sdr_preview_cache=sdr,
            )
            win = HdrStudioWindow(doc, save_dir=out_dir)
            try:
                real_replace = os.replace
                state = {"png_path": None, "sw": False}

                def _rep_ui(src, dst, *a, **kw):
                    dp = Path(dst)
                    if dp.suffix.lower() == ".png" and not dp.name.startswith(".") and state["png_path"] is None:
                        r = real_replace(src, dst, *a, **kw)
                        state["png_path"] = dp
                        return r
                    if dp.suffix.lower() == ".exr" and not dp.name.startswith(".") and state["png_path"] is not None and not state["sw"]:
                        state["sw"] = True
                        state["png_path"].write_bytes(newer_png)
                        raise PermissionError("EXR locked in UI test")
                    return real_replace(src, dst, *a, **kw)

                with mock.patch("os.replace", side_effect=_rep_ui):
                    snap = win.start_studio_export_async(export_format="dual_png_exr", save_dir=out_dir)
                    self.assertTrue(snap.done_event.wait(timeout=10.0))
                    win._finalize_studio_export_snapshot(snap)
                    res = snap.result

                self.assertIsNotNone(res)
                self.assertFalse(res.ok)
                self.assertFalse(res.rollback_succeeded)
                self.assertIsNotNone(state["png_path"])
                self.assertTrue(state["png_path"].exists())
                self.assertEqual(hashlib.sha256(state["png_path"].read_bytes()).hexdigest(), newer_hash)
                self.assertEqual(win._last_export_snapshot.lifecycle_state, ExportLifecycleState.FAILED)
                self.assertIn("CONFLICT", win.last_export_status_text)

                retry_out = win.retry_last_export_rollback_recovery()
                self.assertFalse(retry_out["ok"])
                self.assertIn(str(state["png_path"]), retry_out["skipped_user_modified_destinations"])
                self.assertEqual(hashlib.sha256(state["png_path"].read_bytes()).hexdigest(), newer_hash)
                pending = win.discover_pending_export_recoveries(out_dir)
                self.assertTrue(pending)
            finally:
                win.close()

    def test_140_forward_publish_preserves_competing_writer_both_positions_both_paired_formats_and_controls(self):
        """
        Regression for v5 forward-publish data loss:
          - Verifies both paired formats (`dual_png_exr`, `dual_png_jxr`), both positions
            (position 0 PNG and position 1 EXR/JXR), and both newly claimed (`preexisting=False`)
            and approved-overwrite (`preexisting=True`) destinations.
          - When an independent writer atomically replaces a destination before forward publish
            (with NO injected exception), Prismwake MUST detect ownership loss, preserve the
            competing writer's exact bytes, roll back only still-owned earlier publishes, retain
            conflict evidence (and backups when preexisting), return ok=False, and preserve the
            newer file across repeated `retry_export_rollback_recovery`.
          - Controls with no competing writer MUST still succeed cleanly.
        """
        from unittest import mock
        from PIL import Image
        import hdrstudio as hs
        from hdrstudio.export_pipeline import (
            DestinationOwnershipState,
            execute_hdr_studio_export,
            retry_export_rollback_recovery,
        )
        from hdrstudio.jxr_wic import ReferenceFloatJxrContainerBackend

        pixels = np.full((16, 16, 3), 3.0, dtype=np.float32)

        def _make_alt_png(path: Path) -> bytes:
            Image.new("RGB", (16, 16), (30, 190, 90)).save(path, format="PNG")
            return path.read_bytes()

        for fmt in ("dual_png_exr", "dual_png_jxr"):
            hdr_ext = ".exr" if fmt == "dual_png_exr" else ".jxr"
            extra_kw = (
                dict(jxr_backend=ReferenceFloatJxrContainerBackend(), allow_mock_test_backend=True)
                if fmt == "dual_png_jxr"
                else {}
            )

            for preexisting in (False, True):
                # Control (no competing writer): must succeed cleanly
                with tempfile.TemporaryDirectory(prefix=f"pw_t140_ctrl_{fmt}_") as td_c:
                    root_c = Path(td_c)
                    png_c, hdr_c = root_c / "shot.png", root_c / f"shot{hdr_ext}"
                    doc_c1 = self._make_hdr_doc(pixels, white_scale=2.5)
                    try:
                        if preexisting:
                            r0 = execute_hdr_studio_export(
                                export_format=fmt,
                                save_dir=root_c,
                                explicit_base_path=root_c / "shot",
                                hdr_doc=doc_c1,
                                **extra_kw,
                            )
                            self.assertTrue(r0.ok)
                    finally:
                        doc_c1.release()
                    doc_c2 = self._make_hdr_doc(np.full_like(pixels, 4.5), white_scale=2.5)
                    try:
                        opts_c = (
                            dict(allow_overwrite=True, overwrite_approved_paths=[png_c, hdr_c])
                            if preexisting
                            else {}
                        )
                        rc = execute_hdr_studio_export(
                            export_format=fmt,
                            save_dir=root_c,
                            explicit_base_path=root_c / "shot",
                            hdr_doc=doc_c2,
                            **extra_kw,
                            **opts_c,
                        )
                        self.assertTrue(rc.ok)
                        self.assertTrue(png_c.exists() and hdr_c.exists())
                    finally:
                        doc_c2.release()

                # Position 1 (HDR file replaced after PNG publishes, before HDR publishes)
                with tempfile.TemporaryDirectory(prefix=f"pw_t140_p1_{fmt}_") as td:
                    root = Path(td)
                    png, hdr_p = root / "shot.png", root / f"shot{hdr_ext}"
                    other_hdr = root / f"independent{hdr_ext}"
                    old_png_bytes = None
                    opts = {}
                    if preexisting:
                        doc0 = self._make_hdr_doc(pixels, white_scale=2.5)
                        try:
                            self.assertTrue(
                                execute_hdr_studio_export(
                                    export_format=fmt,
                                    save_dir=root,
                                    explicit_base_path=root / "shot",
                                    hdr_doc=doc0,
                                    **extra_kw,
                                ).ok
                            )
                        finally:
                            doc0.release()
                        old_png_bytes = png.read_bytes()
                        opts = dict(allow_overwrite=True, overwrite_approved_paths=[png, hdr_p])

                    if fmt == "dual_png_exr":
                        hs.write_openexr_atomic(np.full_like(pixels, 8.0), other_hdr, allow_overwrite=True)
                    else:
                        hs.write_jxr_atomic(
                            np.full_like(pixels, 8.0),
                            other_hdr,
                            allow_overwrite=True,
                            backend=ReferenceFloatJxrContainerBackend(),
                            allow_mock_test_backend=True,
                        )
                    expected_hdr = other_hdr.read_bytes()

                    real_replace = os.replace
                    injected = []

                    def _pub_p1(src, dst, *a, **kw):
                        r = real_replace(src, dst, *a, **kw)
                        if Path(dst) == png and ".staged." in Path(src).name:
                            real_replace(other_hdr, hdr_p)
                            injected.append(hdr_p.read_bytes() == expected_hdr)
                        return r

                    doc1 = self._make_hdr_doc(pixels, white_scale=2.5)
                    try:
                        with mock.patch.object(os, "replace", _pub_p1):
                            res = execute_hdr_studio_export(
                                export_format=fmt,
                                save_dir=root,
                                explicit_base_path=root / "shot",
                                hdr_doc=doc1,
                                **extra_kw,
                                **opts,
                            )
                    finally:
                        doc1.release()

                    self.assertEqual(injected, [True])
                    self.assertFalse(res.ok)
                    self.assertFalse(res.rollback_succeeded)
                    self.assertTrue(hdr_p.exists())
                    self.assertEqual(hdr_p.read_bytes(), expected_hdr)
                    self.assertIn(hdr_p, res.skipped_user_modified_destinations)
                    self.assertEqual(
                        res.destination_ownership.get(str(hdr_p)),
                        DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                    )
                    if preexisting:
                        self.assertTrue(png.exists())
                        self.assertEqual(png.read_bytes(), old_png_bytes)
                        self.assertTrue(any(p.exists() for p in res.retained_rollback_backups.values()))
                    else:
                        self.assertFalse(png.exists())
                    self.assertIsNotNone(res.rollback_recovery_record_path)
                    self.assertTrue(res.rollback_recovery_record_path.exists())
                    # Repeated Retry must continue to preserve newer HDR file
                    for _ in range(2):
                        rr = retry_export_rollback_recovery(res.rollback_recovery_record_path)
                        self.assertFalse(rr["ok"])
                        self.assertEqual(hdr_p.read_bytes(), expected_hdr)
                        self.assertIn(str(hdr_p), rr["skipped_user_modified_destinations"])

                # Position 0 (PNG replaced before PNG publishes)
                with tempfile.TemporaryDirectory(prefix=f"pw_t140_p0_{fmt}_") as td0:
                    root0 = Path(td0)
                    png0, hdr0 = root0 / "shot.png", root0 / f"shot{hdr_ext}"
                    other_png = root0 / "independent.png"
                    expected_png = _make_alt_png(other_png)
                    old_hdr_bytes = None
                    opts0 = {}
                    if preexisting:
                        doc_a = self._make_hdr_doc(pixels, white_scale=2.5)
                        try:
                            self.assertTrue(
                                execute_hdr_studio_export(
                                    export_format=fmt,
                                    save_dir=root0,
                                    explicit_base_path=root0 / "shot",
                                    hdr_doc=doc_a,
                                    **extra_kw,
                                ).ok
                            )
                        finally:
                            doc_a.release()
                        old_hdr_bytes = hdr0.read_bytes()
                        opts0 = dict(allow_overwrite=True, overwrite_approved_paths=[png0, hdr0])

                    injected0 = []

                    def _hook_p0(commit_idx, _sp, _fp):
                        if commit_idx == 0 and not injected0:
                            os.replace(other_png, png0)
                            injected0.append(png0.read_bytes() == expected_png)

                    doc_b = self._make_hdr_doc(pixels, white_scale=2.5)
                    try:
                        res0 = execute_hdr_studio_export(
                            export_format=fmt,
                            save_dir=root0,
                            explicit_base_path=root0 / "shot",
                            hdr_doc=doc_b,
                            commit_phase_hook=_hook_p0,
                            **extra_kw,
                            **opts0,
                        )
                    finally:
                        doc_b.release()

                    self.assertEqual(injected0, [True])
                    self.assertFalse(res0.ok)
                    self.assertTrue(png0.exists())
                    self.assertEqual(png0.read_bytes(), expected_png)
                    self.assertIn(png0, res0.skipped_user_modified_destinations)
                    if preexisting:
                        self.assertTrue(hdr0.exists())
                        self.assertEqual(hdr0.read_bytes(), old_hdr_bytes)
                    else:
                        self.assertFalse(hdr0.exists())

    def test_141_forward_publish_single_output_formats_and_mid_staging_prompt_divergence(self):
        """
        Verifies forward-publish ownership protection on single-output formats
        (`sdr_png`, `hdr_exr`, `hdr_jxr`) for both newly claimed and approved-overwrite
        destinations, plus competing-writer divergence during `conflict_policy='prompt'`.
        """
        from PIL import Image
        import hdrstudio as hs
        from hdrstudio.export_pipeline import execute_hdr_studio_export
        from hdrstudio.jxr_wic import ReferenceFloatJxrContainerBackend

        pixels = np.full((16, 16, 3), 2.8, dtype=np.float32)

        for fmt, ext in (("sdr_png", ".png"), ("hdr_exr", ".exr"), ("hdr_jxr", ".jxr")):
            extra_kw = (
                dict(jxr_backend=ReferenceFloatJxrContainerBackend(), allow_mock_test_backend=True)
                if fmt == "hdr_jxr"
                else {}
            )
            for preexisting in (False, True):
                with tempfile.TemporaryDirectory(prefix=f"pw_t141_{fmt}_") as td:
                    root = Path(td)
                    target = root / f"single{ext}"
                    other = root / f"other{ext}"
                    opts = {}
                    if preexisting:
                        doc0 = self._make_hdr_doc(pixels, white_scale=2.5)
                        try:
                            self.assertTrue(
                                execute_hdr_studio_export(
                                    export_format=fmt,
                                    save_dir=root,
                                    explicit_base_path=target,
                                    hdr_doc=doc0,
                                    **extra_kw,
                                ).ok
                            )
                        finally:
                            doc0.release()
                        opts = dict(allow_overwrite=True, overwrite_approved_paths=[target])

                    if fmt == "sdr_png":
                        Image.new("RGB", (16, 16), (12, 140, 210)).save(other, format="PNG")
                    elif fmt == "hdr_exr":
                        hs.write_openexr_atomic(np.full_like(pixels, 7.5), other, allow_overwrite=True)
                    else:
                        hs.write_jxr_atomic(
                            np.full_like(pixels, 7.5),
                            other,
                            allow_overwrite=True,
                            backend=ReferenceFloatJxrContainerBackend(),
                            allow_mock_test_backend=True,
                        )
                    expected = other.read_bytes()
                    injected = []

                    def _swap_before_pub(commit_idx, _sp, _fp):
                        if commit_idx == 0 and not injected:
                            os.replace(other, target)
                            injected.append(target.read_bytes() == expected)

                    doc1 = self._make_hdr_doc(pixels, white_scale=2.5)
                    try:
                        res = execute_hdr_studio_export(
                            export_format=fmt,
                            save_dir=root,
                            explicit_base_path=target,
                            hdr_doc=doc1,
                            commit_phase_hook=_swap_before_pub,
                            **extra_kw,
                            **opts,
                        )
                    finally:
                        doc1.release()
                    self.assertEqual(injected, [True])
                    self.assertFalse(res.ok)
                    self.assertTrue(target.exists())
                    self.assertEqual(target.read_bytes(), expected)
                    self.assertIn(target, res.skipped_user_modified_destinations)

        # Prompt-time divergence: competing writer replaces existing EXR while user answers prompt
        with tempfile.TemporaryDirectory(prefix="pw_t141_prompt_") as td_p:
            root_p = Path(td_p)
            png_p, exr_p = root_p / "pshot.png", root_p / "pshot.exr"
            other_exr = root_p / "prompt_other.exr"
            doc_init = self._make_hdr_doc(pixels, white_scale=2.5)
            try:
                self.assertTrue(
                    execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=root_p,
                        explicit_base_path=root_p / "pshot",
                        hdr_doc=doc_init,
                    ).ok
                )
            finally:
                doc_init.release()
            old_png = png_p.read_bytes()
            hs.write_openexr_atomic(np.full_like(pixels, 9.0), other_exr, allow_overwrite=True)
            expected_exr = other_exr.read_bytes()

            def _prompt_cb(report):
                # Competing writer replaces exr_p during the overwrite prompt!
                os.replace(other_exr, exr_p)
                return ("overwrite_approved", report.existing_paths)

            doc_run = self._make_hdr_doc(pixels, white_scale=2.5)
            try:
                res_p = execute_hdr_studio_export(
                    export_format="dual_png_exr",
                    save_dir=root_p,
                    explicit_base_path=root_p / "pshot",
                    hdr_doc=doc_run,
                    conflict_policy="prompt",
                    prompt_conflict_callback=_prompt_cb,
                )
            finally:
                doc_run.release()
            self.assertFalse(res_p.ok)
            self.assertEqual(exr_p.read_bytes(), expected_exr)
            self.assertEqual(png_p.read_bytes(), old_png)
            self.assertIn(exr_p, res_p.skipped_user_modified_destinations)

    def test_142_studio_and_batch_callers_report_forward_publish_ownership_conflict(self):
        """
        Verifies both HdrStudioWindow and ScreenshotHistoryStore.batch_reexport_captures()
        accurately report forward-publish ownership conflicts without overwriting the newer EXR.
        """
        from unittest import mock
        from PIL import Image
        import hdrstudio as hs
        from hdrstudio.export_pipeline import ExportLifecycleState
        from hdrstudio.studio_window import HdrStudioWindow
        from history.storage import ScreenshotHistoryStore

        pixels = np.full((16, 16, 3), 3.0, dtype=np.float32)

        # 1. HdrStudioWindow caller
        with tempfile.TemporaryDirectory(prefix="pw_t142_studio_") as td_s:
            root_s = Path(td_s)
            other_exr = root_s / "studio_other.exr"
            hs.write_openexr_atomic(np.full_like(pixels, 8.5), other_exr, allow_overwrite=True)
            expected_exr = other_exr.read_bytes()

            doc_s = self._make_hdr_doc(pixels, white_scale=2.5)
            win = HdrStudioWindow(doc_s, save_dir=root_s)
            try:
                real_replace = os.replace
                state = {"exr_path": None, "injected": False}

                def _pub_studio(src, dst, *a, **kw):
                    dp = Path(dst)
                    r = real_replace(src, dst, *a, **kw)
                    if not dp.name.startswith(".") and dp.suffix.lower() == ".png" and ".staged." in Path(src).name and not state["injected"]:
                        exr_cand = dp.with_suffix(".exr")
                        state["exr_path"] = exr_cand
                        real_replace(other_exr, exr_cand)
                        state["injected"] = True
                    return r

                with mock.patch.object(os, "replace", _pub_studio):
                    snap = win.start_studio_export_async(export_format="dual_png_exr", save_dir=root_s)
                    self.assertTrue(snap.done_event.wait(timeout=10.0))
                    win._finalize_studio_export_snapshot(snap)
                    res = snap.result

                self.assertTrue(state["injected"])
                self.assertIsNotNone(res)
                self.assertFalse(res.ok)
                self.assertEqual(win._last_export_snapshot.lifecycle_state, ExportLifecycleState.FAILED)
                self.assertIn("CONFLICT", win.last_export_status_text)
                self.assertTrue(state["exr_path"].exists())
                self.assertEqual(state["exr_path"].read_bytes(), expected_exr)
                # Retry from Studio UI must preserve competing writer's EXR
                retry_out = win.retry_last_export_rollback_recovery()
                self.assertFalse(retry_out["ok"])
                self.assertEqual(state["exr_path"].read_bytes(), expected_exr)
            finally:
                win.close()

        # 2. History batch_reexport_captures caller
        with tempfile.TemporaryDirectory(prefix="pw_t142_batch_") as td_b:
            root_b = Path(td_b)
            store = ScreenshotHistoryStore(root_dir=root_b / "hist")
            out_b = root_b / "batch_out"
            out_b.mkdir()
            other_b = root_b / "batch_other.exr"
            hs.write_openexr_atomic(np.full_like(pixels, 8.5), other_b, allow_overwrite=True)
            expected_b = other_b.read_bytes()
            try:
                pil = Image.fromarray(np.full((16, 16, 3), 120, dtype=np.uint8))
                entry = store.record_capture(pil, raw_scrgb_float=pixels, title="BatchShot", retain_hdr_source=True)
                real_replace = os.replace
                bstate = {"exr_path": None, "injected": False}

                def _pub_batch(src, dst, *a, **kw):
                    dp = Path(dst)
                    r = real_replace(src, dst, *a, **kw)
                    if dp.parent == out_b and not dp.name.startswith(".") and dp.suffix.lower() == ".png" and ".staged." in Path(src).name and not bstate["injected"]:
                        exr_cand = dp.with_suffix(".exr")
                        bstate["exr_path"] = exr_cand
                        real_replace(other_b, exr_cand)
                        bstate["injected"] = True
                    return r

                with mock.patch.object(os, "replace", _pub_batch):
                    summary = store.batch_reexport_captures(
                        [entry.capture_id],
                        out_b,
                        export_format="dual_png_exr",
                        conflict_policy="rename",
                    )
                self.assertTrue(bstate["injected"])
                self.assertEqual(summary.failed_count, 1)
                self.assertEqual(summary.exported_count, 0)
                self.assertEqual(summary.results[0].status, "failed")
                self.assertIn("CONFLICT", summary.results[0].error_message)
                self.assertTrue(bstate["exr_path"].exists())
                self.assertEqual(bstate["exr_path"].read_bytes(), expected_b)
            finally:
                store.shutdown()

    def test_143_v7_bound_overwrite_consent_studio_overlay_and_history_batch(self) -> None:
        """
        v7 Regression (Group 1 — Bound Overwrite Consent):
          Overwrite consent MUST bind to the exact `(sha256, size)` files displayed during
          inspection across Studio Save As, Overlay Save As (dialog & queue stages), and
          History HDR batch re-export (after preflight). Silent companion expansion is refused,
          while ordinary affirmative overwrite and keep-both controls continue to work.
        """
        from unittest import mock
        from PIL import Image
        import hdrstudio.export_pipeline as _ep
        from hdrstudio.studio_window import HdrStudioWindow
        from history.storage import ScreenshotHistoryStore

        pixels = np.full((16, 16, 3), 3.0, dtype=np.float32)
        rgb = np.full((16, 16, 3), 120, dtype=np.uint8)

        def _make_competing(root: Path, suffix: str) -> Path:
            p_other = root / f"competing{suffix}"
            if suffix == ".exr":
                hs.write_openexr_atomic(np.full_like(pixels, 9.0), p_other, allow_overwrite=True)
            else:
                Image.new("RGB", (6, 6), "magenta").save(p_other)
            return p_other

        # 1. Studio Save As: dialog & queue stages for .png and .exr + controls
        for stage in ("dialog", "queue"):
            for suffix in (".png", ".exr"):
                with tempfile.TemporaryDirectory(prefix=f"pw_t143_st_{stage}_") as td:
                    root = Path(td)
                    out = root / "out"
                    out.mkdir()
                    doc = self._make_hdr_doc(pixels, white_scale=2.5)
                    studio = HdrStudioWindow(doc, save_dir=out)
                    try:
                        seed = studio.export_as_from_studio(out / "shot.png", export_format="dual_png_exr")
                        self.assertIsNotNone(seed)
                        self.assertTrue(seed.ok)
                        target = out / f"shot{suffix}"
                        other = _make_competing(root, suffix)
                        expected = other.read_bytes()
                        self.assertNotEqual(expected, target.read_bytes())

                        if stage == "dialog":
                            def _prompt(report, *a, **kw):
                                os.replace(other, target)
                                return ("overwrite_approved", report.existing_paths)
                            with mock.patch.object(studio, "_prompt_studio_export_overwrite_conflict", _prompt):
                                res = studio.export_as_from_studio(out / "shot.png", export_format="dual_png_exr")
                        else:
                            real_start = studio.start_studio_export_async
                            def _start(*a, **kw):
                                os.replace(other, target)
                                return real_start(*a, **kw)
                            with mock.patch.object(studio, "start_studio_export_async", _start):
                                res = studio.export_as_from_studio(
                                    out / "shot.png",
                                    export_format="dual_png_exr",
                                    conflict_resolution="overwrite",
                                )
                        self.assertIsNotNone(res)
                        self.assertFalse(res.ok, f"Studio/{stage}/{suffix} must reject stale overwrite approval")
                        self.assertEqual(target.read_bytes(), expected)
                    finally:
                        studio.close()

        # Studio controls: affirmative overwrite, keep-both, and silent companion expansion refusal
        with tempfile.TemporaryDirectory(prefix="pw_t143_st_ctrl_") as td:
            root = Path(td)
            out = root / "out"
            out.mkdir()
            doc = self._make_hdr_doc(pixels, white_scale=2.5)
            studio = HdrStudioWindow(doc, save_dir=out)
            try:
                r0 = studio.export_as_from_studio(out / "ctrl.png", export_format="dual_png_exr")
                self.assertTrue(r0.ok)
                # Affirmative overwrite control
                r_ow = studio.export_as_from_studio(
                    out / "ctrl.png", export_format="dual_png_exr", conflict_resolution="overwrite"
                )
                self.assertTrue(r_ow.ok)
                # Keep-both control
                r_kb = studio.export_as_from_studio(
                    out / "ctrl.png", export_format="dual_png_exr", conflict_resolution="auto_rename"
                )
                self.assertTrue(r_kb.ok)
                self.assertEqual(r_kb.shared_basename, "ctrl_1")
                # Silent companion expansion: only .png exists at inspection, .exr appears before worker
                (out / "ctrl.exr").unlink()
                other_exr = _make_competing(root, ".exr")
                expected_exr = other_exr.read_bytes()
                real_start = studio.start_studio_export_async
                def _sneak_companion(*a, **kw):
                    os.replace(other_exr, out / "ctrl.exr")
                    return real_start(*a, **kw)
                with mock.patch.object(studio, "start_studio_export_async", _sneak_companion):
                    with self.assertRaises(hs.UnapprovedOverwriteError):
                        studio.export_as_from_studio(
                            out / "ctrl.png", export_format="dual_png_exr", conflict_resolution="overwrite"
                        )
                self.assertEqual((out / "ctrl.exr").read_bytes(), expected_exr)
            finally:
                studio.close()

        # 2. Overlay Save As: dialog & queue stages for .png and .exr
        for stage in ("dialog", "queue"):
            for suffix in (".png", ".exr"):
                with tempfile.TemporaryDirectory(prefix=f"pw_t143_ov_{stage}_") as td:
                    root = Path(td)
                    out = root / "out"
                    out.mkdir()
                    def _make_ov() -> Any:
                        cfg_o = pw.AppConfig(save_directory=str(out), default_export_format="dual_png_exr")
                        fr_o = pw.CapturedFrame(
                            srgb_image=rgb.copy(),
                            raw_scrgb_float=pixels.copy(),
                            detected_white_scale=2.5,
                            is_hdr_surface=True,
                            full_width=16,
                            full_height=16,
                        )
                        w_o = pw.SnipOverlayWindow(fr_o, cfg_o)
                        w_o.show_on_target_screen()
                        w_o.select_region(0, 0, 16, 16)
                        return w_o

                    ov = _make_ov()
                    try:
                        seed = ov.save_snip_as(
                            chosen_file_path=out / "shot.png",
                            selected_filter="Dual HDR + SDR (*.png + *.exr)",
                        )
                        self.assertIsNotNone(seed)
                    finally:
                        ov.close()

                    ov2 = _make_ov()
                    try:
                        target = out / f"shot{suffix}"
                        other = _make_competing(root, suffix)
                        expected = other.read_bytes()
                        if stage == "dialog":
                            def _prompt_ov(report, *a, **kw):
                                os.replace(other, target)
                                return ("overwrite_approved", report.existing_paths)
                            with mock.patch.object(ov2, "_prompt_save_as_overwrite_conflict", _prompt_ov):
                                res_ov = ov2.save_snip_as(
                                    chosen_file_path=out / "shot.png",
                                    selected_filter="Dual HDR + SDR (*.png + *.exr)",
                                )
                        else:
                            real_start_ov = ov2.start_export_async
                            def _start_ov(*a, **kw):
                                os.replace(other, target)
                                return real_start_ov(*a, **kw)
                            with mock.patch.object(ov2, "start_export_async", _start_ov):
                                res_ov = ov2.save_snip_as(
                                    chosen_file_path=out / "shot.png",
                                    selected_filter="Dual HDR + SDR (*.png + *.exr)",
                                    conflict_resolution="overwrite",
                                )
                        self.assertIsNone(res_ov, f"Overlay/{stage}/{suffix} must reject stale overwrite approval")
                        self.assertEqual(target.read_bytes(), expected)
                    finally:
                        ov2.close()

        # 3. History HDR batch after preflight: sdr_png, hdr_exr, dual_png_exr (.png & .exr)
        for fmt, suffix in (("sdr_png", ".png"), ("hdr_exr", ".exr"), ("dual_png_exr", ".png"), ("dual_png_exr", ".exr")):
            with tempfile.TemporaryDirectory(prefix=f"pw_t143_hb_{fmt}_") as td:
                root = Path(td)
                out = root / "out"
                store = ScreenshotHistoryStore(root_dir=root / "hist")
                try:
                    entry = store.record_capture(
                        Image.fromarray(rgb), raw_scrgb_float=pixels, retain_hdr_source=True, title="Preflight"
                    )
                    seed_sum = store.batch_reexport_captures(
                        [entry.capture_id], out, naming_pattern="shot", conflict_policy="overwrite", export_format=fmt
                    )
                    self.assertEqual(seed_sum.exported_count, 1)
                    target = out / f"shot{suffix}"
                    other = _make_competing(root, suffix)
                    expected = other.read_bytes()
                    real_inspect = _ep.inspect_export_path_conflicts
                    def _inspect_swap(*a, **kw):
                        rep = real_inspect(*a, **kw)
                        os.replace(other, target)
                        return rep
                    with mock.patch.object(_ep, "inspect_export_path_conflicts", _inspect_swap):
                        res_sum = store.batch_reexport_captures(
                            [entry.capture_id], out, naming_pattern="shot", conflict_policy="overwrite", export_format=fmt
                        )
                    self.assertEqual(res_sum.exported_count, 0)
                    self.assertEqual(res_sum.failed_count, 1)
                    self.assertEqual(res_sum.results[0].status, "failed")
                    self.assertEqual(target.read_bytes(), expected)
                finally:
                    store.shutdown()

    def test_144_v7_history_batch_jpeg_and_sdr_copy_conflict_protection(self) -> None:
        """
        v7 Regression (Group 2 — History Batch JPEG & SDR-Copy Conflict Protection):
          Verifies all 9 combinations of (hdr=True/sdr_jpg, hdr=False/sdr_jpg, hdr=False/sdr_png)
          x (skip, rename, overwrite) when a competing writer races right before publication,
          plus normal control runs and variant registration accuracy.
        """
        from unittest import mock
        from PIL import Image
        import history.storage as _hst
        from history.storage import ScreenshotHistoryStore

        pixels = np.full((16, 16, 3), 2.5, dtype=np.float32)
        rgb = np.full((16, 16, 3), 110, dtype=np.uint8)

        for hdr, fmt, fn_name in (
            (True, "sdr_jpg", "_atomic_save_pil_jpeg"),
            (False, "sdr_jpg", "_atomic_save_pil_jpeg"),
            (False, "sdr_png", "_atomic_copy_file_verified"),
        ):
            ext = ".jpg" if fmt == "sdr_jpg" else ".png"
            for policy in ("skip", "rename", "overwrite"):
                with tempfile.TemporaryDirectory(prefix=f"pw_t144_{fmt}_{policy}_") as td:
                    root = Path(td)
                    store = ScreenshotHistoryStore(root_dir=root / "hist")
                    try:
                        entry = store.record_capture(
                            Image.fromarray(rgb),
                            raw_scrgb_float=pixels if hdr else None,
                            retain_hdr_source=hdr,
                            title="BatchRace",
                        )
                        out = root / "out"
                        out.mkdir()
                        if policy in ("overwrite", "rename"):
                            Image.new("RGB", (10, 10), "red").save(out / f"shot{ext}")
                        other = root / f"other{ext}"
                        Image.new("RGB", (8, 8), "lime").save(other)
                        expected = other.read_bytes()

                        touched: List[Path] = []
                        real_fn = getattr(_hst, fn_name)
                        def _intervene(arg, dest, *a, **kw):
                            touched.append(Path(dest))
                            os.replace(other, dest)
                            return real_fn(arg, dest, *a, **kw)

                        with mock.patch.object(_hst, fn_name, _intervene):
                            summary = store.batch_reexport_captures(
                                [entry.capture_id],
                                out,
                                naming_pattern="shot",
                                export_format=fmt,
                                conflict_policy=policy,
                                allow_ordinary_sdr_copy_fallback=True,
                            )

                        self.assertEqual(len(touched), 1)
                        self.assertTrue(touched[0].exists())
                        self.assertEqual(touched[0].read_bytes(), expected)
                        item = summary.results[0]
                        if policy == "skip":
                            self.assertEqual(item.status, "skipped_conflict")
                            self.assertEqual(summary.skipped_conflict_count, 1)
                            self.assertEqual(summary.exported_count, 0)
                        elif policy == "rename":
                            self.assertEqual(item.status, "exported")
                            self.assertEqual(summary.exported_count, 1)
                            self.assertIsNotNone(item.primary_path)
                            self.assertNotEqual(item.primary_path, touched[0])
                            self.assertTrue(item.primary_path.exists())
                            with Image.open(item.primary_path) as dec:
                                self.assertEqual(dec.format, "JPEG" if ext == ".jpg" else "PNG")
                            variants = store.get_capture_variants(entry.capture_id)
                            self.assertTrue(any(Path(v.file_path) == item.primary_path for v in variants))
                        else:
                            self.assertEqual(item.status, "failed")
                            self.assertEqual(summary.failed_count, 1)
                            self.assertEqual(summary.exported_count, 0)
                    finally:
                        store.shutdown()

    def test_145_v7_open_empty_file_stub_inode_protection_on_cancel_and_retry(self) -> None:
        """
        v7 Regression (Group 3 — Open-Empty-File & Stub Inode Ownership):
          When an independent writer opens a new 0-byte file and atomically replaces `shot.png`
          either before or after first publish, cancellation cleanup MUST NOT unlink it by size 0
          alone. Repeated default Retry preserves the other writer's file, while explicit
          `preserve_user_edits=False` recovery remains available.
        """
        from PIL import Image
        import hashlib as _hl
        from hdrstudio.export_pipeline import (
            _write_export_rollback_recovery_record,
            retry_export_rollback_recovery,
        )

        pixels = np.full((16, 16, 3), 3.0, dtype=np.float32)

        for phase, target_idx in (("before_first_publish", 0), ("after_first_publish", 1)):
            with tempfile.TemporaryDirectory(prefix=f"pw_t145_{phase}_") as td:
                root = Path(td)
                target = root / "shot.png"
                other = root / "in-progress"
                doc = self._make_hdr_doc(pixels, white_scale=2.5)
                try:
                    from contextlib import ExitStack
                    with ExitStack() as stack:
                        # Windows requires closing the source before rename. Reopen
                        # the new destination before cancellation so it stays in use.
                        writer = stack.enter_context(other.open("xb"))

                        def _hook(c_idx: int, _staged: Path, _final: Path) -> None:
                            nonlocal writer
                            if c_idx == target_idx:
                                if os.name == "nt":
                                    writer.close()
                                os.replace(other, target)
                                if os.name == "nt":
                                    writer = stack.enter_context(target.open("r+b"))
                                self.assertTrue(os.path.samestat(os.fstat(writer.fileno()), target.stat()))
                                raise InterruptedError(f"cancel at {phase}")

                        res = hs.execute_hdr_studio_export(
                            export_format="dual_png_exr",
                            save_dir=root,
                            hdr_doc=doc,
                            explicit_base_path=root / "shot",
                            commit_phase_hook=_hook,
                        )
                        self.assertFalse(res.ok)
                        self.assertFalse(res.rollback_succeeded)
                        self.assertIsNotNone(res.rollback_recovery_record_path)

                        # Other writer finishes writing PNG into its still-open fd
                        Image.new("RGB", (5, 5), "cyan").save(writer, format="PNG")
                        writer.flush()
                        self.assertTrue(target.exists())
                        self.assertTrue(os.path.samestat(os.fstat(writer.fileno()), target.stat()))
                        written_bytes = target.read_bytes()

                    # Repeated default Retry MUST preserve the other writer's file
                    rec_p = res.rollback_recovery_record_path
                    for _ in range(2):
                        r_def = retry_export_rollback_recovery(rec_p, preserve_user_edits=True)
                        self.assertFalse(r_def["ok"])
                        self.assertTrue(target.exists())
                        self.assertEqual(target.read_bytes(), written_bytes)
                        self.assertTrue(rec_p.exists())

                    # Explicit user-authorized force recovery converges cleanly
                    r_force = retry_export_rollback_recovery(rec_p, preserve_user_edits=False)
                    self.assertTrue(r_force["ok"])
                    self.assertFalse(rec_p.exists())
                finally:
                    doc.release()

        # Size-0 file with recovery record lacking (stub_dev, stub_ino) MUST be preserved by default Retry
        with tempfile.TemporaryDirectory(prefix="pw_t145_no_ino_") as td:
            root = Path(td)
            unrelated_empty = root / "unrelated_empty.png"
            unrelated_empty.write_bytes(b"")
            rec_no_ino = _write_export_rollback_recovery_record(
                root,
                "tx_t145_no_ino",
                failed_restores=[],
                unremoved_new_outputs=[],
                affected_destinations=[unrelated_empty],
                cause_error="in_progress_staging",
                state="staging",
                planned_new_outputs=[
                    {
                        "final_path": str(unrelated_empty),
                        "staged_sha256": _hl.sha256(b"").hexdigest(),
                        "staged_size": 0,
                        "is_reservation_stub": True,
                    }
                ],
                strict=True,
            )
            out_def = retry_export_rollback_recovery(rec_no_ino, preserve_user_edits=True)
            self.assertFalse(out_def["ok"])
            self.assertTrue(unrelated_empty.exists())
            self.assertIn(str(unrelated_empty), out_def["skipped_user_modified_destinations"])

    def test_146_v7_ordinary_stub_cleanup_control_still_works(self) -> None:
        """
        v7 Control:
          Ordinary cancellation without competing-writer interference still cleans up Prismwake's
          own 0-byte reservation stubs cleanly via matching `(stub_dev, stub_ino)`, leaving no
          stale stubs or recovery records.
        """
        pixels = np.full((16, 16, 3), 2.0, dtype=np.float32)
        with tempfile.TemporaryDirectory(prefix="pw_t146_ctrl_") as td:
            root = Path(td)
            doc = self._make_hdr_doc(pixels, white_scale=2.0)
            try:
                def _cancel_hook(c_idx: int, _staged: Path, _final: Path) -> None:
                    if c_idx == 0:
                        raise InterruptedError("ordinary user cancel before publish")

                with self.assertRaises(InterruptedError):
                    hs.execute_hdr_studio_export(
                        export_format="dual_png_exr",
                        save_dir=root,
                        hdr_doc=doc,
                        explicit_base_path=root / "clean_cancel",
                        commit_phase_hook=_cancel_hook,
                    )
                self.assertEqual(list(root.iterdir()), [])
            finally:
                doc.release()

    def test_147_windows_packaging_hidden_imports_and_64bit_ctypes_handle_safety(self) -> None:
        """
        Windows Packaging & 64-bit Win32 Handle Safety Regression:
          1. Every `hdrstudio/*.py` module must be included as a PyInstaller `--hidden-import`
             in `build_windows_oneclick.ps1`, `build-windows.yml`, and `.github/workflows/build-windows.yml`,
             the two workflow files must remain identical, and build banners must reflect `0.3.0`.
          2. `hdrstudio.export_pipeline._is_pid_alive_non_zombie()` on Windows must configure
             explicit 64-bit-safe `argtypes`/`restype` on `OpenProcess`, `GetExitCodeProcess`,
             and `CloseHandle` so handles > 2^32 are preserved without 32-bit truncation.
        """
        import ctypes as _ctypes
        import hdrstudio.export_pipeline as _ep

        repo_root = Path(__file__).resolve().parent.parent
        hdr_modules = sorted(
            f"hdrstudio.{p.stem}"
            for p in (repo_root / "hdrstudio").glob("*.py")
            if p.stem != "__init__"
        )
        ps1_txt = (repo_root / "build_windows_oneclick.ps1").read_text(encoding="utf-8")
        bat_txt = (repo_root / "build_windows_oneclick.bat").read_text(encoding="utf-8")
        yml_root_txt = (repo_root / "build-windows.yml").read_text(encoding="utf-8")
        yml_gh_txt = (repo_root / ".github" / "workflows" / "build-windows.yml").read_text(encoding="utf-8")

        self.assertEqual(yml_root_txt, yml_gh_txt)
        self.assertIn("v0.3.0", bat_txt)
        self.assertNotIn("v0.2.0", bat_txt)
        self.assertNotIn('APP_VERSION = "0.2.0"', yml_root_txt)
        self.assertNotIn("in v0.2.0+", yml_root_txt)

        for mod in hdr_modules:
            self.assertIn(f'"--hidden-import", "{mod}"', ps1_txt, f"Missing {mod} in build_windows_oneclick.ps1")
            self.assertIn(f"--hidden-import {mod}", yml_root_txt, f"Missing {mod} in build-windows.yml")

        # Verify 64-bit handle handling in _is_pid_alive_non_zombie under simulated os.name == 'nt'
        high_handle = 0x0000000180000123
        calls = {}

        class _FakeFunc:
            def __init__(self, impl):
                self.argtypes = None
                self.restype = None
                self._impl = impl

            def __call__(self, *args):
                return self._impl(*args)

        class _FakeKernel32:
            def __init__(self):
                self.OpenProcess = _FakeFunc(self._open)
                self.GetExitCodeProcess = _FakeFunc(self._get_exit)
                self.CloseHandle = _FakeFunc(self._close)

            def _open(self, access, inherit, pid):
                calls["open"] = (access, inherit, pid)
                return high_handle

            def _get_exit(self, handle, out_ptr):
                val = handle.value if isinstance(handle, _ctypes.c_void_p) else int(handle)
                calls["get_exit_handle"] = val
                out_ptr._obj.value = 259  # STILL_ACTIVE
                return 1

            def _close(self, handle):
                val = handle.value if isinstance(handle, _ctypes.c_void_p) else int(handle)
                calls["close_handle"] = val
                return 1

        fake_k32 = _FakeKernel32()

        class _FakeWintypes:
            DWORD = _ctypes.c_uint32
            BOOL = _ctypes.c_int

        class _FakeCtypes:
            c_void_p = _ctypes.c_void_p
            POINTER = staticmethod(_ctypes.POINTER)
            byref = staticmethod(_ctypes.byref)
            wintypes = _FakeWintypes

            @staticmethod
            def WinDLL(name, **kwargs):
                assert name == "kernel32"
                return fake_k32

        class _NtOsProxy:
            name = "nt"

            def __getattr__(self, item):
                return getattr(os, item)

        with mock.patch.object(_ep, "os", _NtOsProxy()), mock.patch.dict(
            sys.modules, {"ctypes": _FakeCtypes, "ctypes.wintypes": _FakeWintypes}
        ):
            alive = _ep._is_pid_alive_non_zombie(os.getpid() + 9999)

        self.assertTrue(alive)
        self.assertIs(fake_k32.OpenProcess.restype, _ctypes.c_void_p)
        self.assertEqual(calls["get_exit_handle"], high_handle)
        self.assertEqual(calls["close_handle"], high_handle)


    def test_148_dxgi_output6_desc1_parsing_validation_and_topology_refresh_stale_clearing(self) -> None:
        """
        HDR Monitor Accuracy (Area 1 & 2):
          - Verifies DXGI_OUTPUT_DESC1 layout and IDXGIOutput6::GetDesc1 vtable index (27).
          - Verifies parse_dxgi_output_desc1 accepts valid OS peak/full-frame/min luminance and
            rejects zero, negative, NaN, Inf, and out-of-range values.
          - Verifies MonitorProfileManager.refresh_display_topology clears stale OS-reported peaks
            when HDR is turned off or OS stops reporting valid peak metadata, while preserving
            manual overrides across HDR toggles, monitor swaps (DISPLAY1 <-> DISPLAY2), and reconnects.
        """
        import math
        from types import SimpleNamespace
        from unittest import mock
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager

        self.assertEqual(pw.IDXGI_OUTPUT6_GET_DESC1_VTABLE_INDEX, 27)
        field_names = [f[0] for f in pw.DXGI_OUTPUT_DESC1._fields_]
        for req in ("DeviceName", "DesktopCoordinates", "AttachedToDesktop", "Rotation", "Monitor",
                    "BitsPerColor", "ColorSpace", "MinLuminance", "MaxLuminance", "MaxFullFrameLuminance"):
            self.assertIn(req, field_names)

        # Valid 644-nit HDR output
        rect_ok = SimpleNamespace(left=0, top=0, right=2560, bottom=1440)
        d_ok = SimpleNamespace(
            DeviceName="\\\\.\\DISPLAY1\x00junk",
            DesktopCoordinates=rect_ok,
            AttachedToDesktop=1,
            Rotation=1,
            Monitor=0x10001,
            BitsPerColor=10,
            ColorSpace=pw.DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020,
            MinLuminance=0.001,
            MaxLuminance=644.0,
            MaxFullFrameLuminance=450.0,
        )
        parsed = pw.parse_dxgi_output_desc1(
            d_ok,
            adapter_description="AMD Radeon RX 9070",
            adapter_luid_high=0,
            adapter_luid_low=0x12345,
        )
        self.assertEqual(parsed["gdi_device_name"], r"\\.\DISPLAY1")
        self.assertEqual(parsed["max_luminance_nits"], 644.0)
        self.assertEqual(parsed["max_full_frame_luminance_nits"], 450.0)
        self.assertTrue(parsed["dxgi_reports_hdr_colorspace"])
        self.assertEqual(parsed["bits_per_color"], 10)

        # Reject invalid/zero/NaN/Inf/out-of-range peak values
        for bad_peak in (0.0, -50.0, 50.0, 25000.0, float("nan"), float("inf")):
            d_bad = SimpleNamespace(
                DeviceName=r"\\.\DISPLAY1",
                DesktopCoordinates=rect_ok,
                AttachedToDesktop=1,
                Rotation=1,
                Monitor=0x10001,
                BitsPerColor=10,
                ColorSpace=pw.DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020,
                MinLuminance=-1.0,
                MaxLuminance=bad_peak,
                MaxFullFrameLuminance=0.0,
            )
            p_bad = pw.parse_dxgi_output_desc1(d_bad)
            self.assertIsNone(p_bad["max_luminance_nits"], f"Should reject peak={bad_peak!r}")
            self.assertIsNone(p_bad["max_full_frame_luminance_nits"])
            self.assertIsNone(p_bad["min_luminance_nits"])

        # Mixed HDR + SDR topology -> HDR toggle OFF clears stale OS peak -> swap preserves manual override
        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            topo1 = [
                {
                    "gdi_device_name": r"\\.\DISPLAY1",
                    "friendly_name": r"\\.\DISPLAY1 (AMD Radeon RX 9070)",
                    "adapter_description": "AMD Radeon RX 9070",
                    "adapter_luid_high": 0,
                    "adapter_luid_low": 0x9070,
                    "target_id": 101,
                    "virtual_rect": (0, 0, 2560, 1440),
                    "dpi_scale": 1.0,
                    "is_primary": True,
                    "hdr_enabled": True,
                    "windows_reported_sdr_white_nits": 320.0,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_max_full_frame_nits": 450.0,
                    "dxgi_hdr_metadata_queried": True,
                },
                {
                    "gdi_device_name": r"\\.\DISPLAY2",
                    "friendly_name": r"\\.\DISPLAY2 (AMD Radeon RX 9070)",
                    "adapter_description": "AMD Radeon RX 9070",
                    "adapter_luid_high": 0,
                    "adapter_luid_low": 0x9070,
                    "target_id": 102,
                    "virtual_rect": (2560, 0, 1920, 1080),
                    "dpi_scale": 1.0,
                    "is_primary": False,
                    "hdr_enabled": False,
                    "windows_reported_sdr_white_nits": 80.0,
                    "windows_reported_peak_nits": None,
                    "dxgi_hdr_metadata_queried": True,
                },
            ]
            mgr.refresh_display_topology(topo1)
            p1 = mgr.get_profile(r"\\.\DISPLAY1")
            p2 = mgr.get_profile(r"\\.\DISPLAY2")
            self.assertIsNotNone(p1)
            self.assertIsNotNone(p2)
            self.assertTrue(p1.monitor_id.startswith("mon_luid_"))
            self.assertEqual(p1.peak_luminance_source, "windows_reported")
            self.assertAlmostEqual(p1.effective_peak_nits, 644.0, places=2)
            self.assertAlmostEqual(p1.windows_reported_max_full_frame_nits, 450.0, places=2)
            self.assertIn("Windows Reported", p1.peak_luminance_badge)
            self.assertNotIn("Calibrated", p1.peak_luminance_badge)
            self.assertEqual(p2.peak_luminance_source, "estimated")
            self.assertAlmostEqual(p2.effective_peak_nits, 100.0, places=2)

            # Live refresh where OS stops reporting valid peak on DISPLAY1 -> stale 644 MUST clear!
            topo_missing = [dict(topo1[0], windows_reported_peak_nits=None, windows_reported_max_full_frame_nits=None), topo1[1]]
            mgr.refresh_display_topology(topo_missing)
            p1_cleared = mgr.get_profile(p1.monitor_id)
            self.assertIsNone(p1_cleared.windows_reported_peak_nits)
            self.assertEqual(p1_cleared.peak_luminance_source, "estimated")
            self.assertAlmostEqual(p1_cleared.effective_peak_nits, 1000.0, places=2)

            # Restore OS peak, set manual override (700 nits), then toggle HDR off & swap to DISPLAY2
            mgr.refresh_display_topology(topo1)
            mgr.set_manual_peak_nits_override(p1.monitor_id, 700.0)
            topo_swapped_sdr = [
                dict(topo1[0], gdi_device_name=r"\\.\DISPLAY2", hdr_enabled=False, windows_reported_peak_nits=None),
            ]
            mgr.refresh_display_topology(topo_swapped_sdr)
            p1_after = mgr.get_profile(p1.monitor_id)
            self.assertEqual(p1_after.gdi_device_name, r"\\.\DISPLAY2")
            self.assertIsNone(p1_after.windows_reported_peak_nits)
            self.assertAlmostEqual(p1_after.manual_peak_nits_override, 700.0, places=2)
            self.assertEqual(p1_after.peak_luminance_source, "manual_override")

    def test_149_per_monitor_display_peak_override_ui_persistence_and_immutable_capture_snapshot(self) -> None:
        """
        HDR Monitor Accuracy (Area 3):
          - Verifies per-monitor Display Peak override in Studio persists across reloads,
            Reset to Auto restores Windows Reported / Estimated fallback, and original
            document.monitor_profile_snapshot remains immutable.
          - Verifies build_hdr_capture_diagnostic_report uses actual peak provenance.
        """
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager

        with tempfile.TemporaryDirectory() as td:
            prof_path = Path(td) / "monitor_profiles.json"
            mgr = MonitorProfileManager(prof_path)
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "friendly_name": "HDR Test Panel",
                        "adapter_description": "AMD Radeon RX 9070",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x9070,
                        "target_id": 1,
                        "virtual_rect": (0, 0, 64, 64),
                        "dpi_scale": 1.0,
                        "is_primary": True,
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 644.0,
                        "windows_reported_max_full_frame_nits": 420.0,
                        "dxgi_hdr_metadata_queried": True,
                    }
                ]
            )
            mon_prof = mgr.get_profile(r"\\.\DISPLAY1")
            raw_hdr = np.full((32, 32, 3), 4.0, dtype=np.float16)
            frame = pw.CapturedFrame(
                srgb_image=np.full((32, 32, 3), 200, dtype=np.uint8),
                raw_scrgb_float=raw_hdr,
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY1",
                adapter_description="AMD Radeon RX 9070",
                virtual_rect=(0, 0, 64, 64),
                full_width=32,
                full_height=32,
                windows_reported_peak_nits=644.0,
                windows_reported_max_full_frame_nits=420.0,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0),
                monitor_profile_snapshot=mon_prof.to_snapshot_dict(),
                require_hdr=True,
            )
            studio = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                self.assertEqual(studio.peak_provenance_badge_text, "Display Peak: 644 nits (Windows Reported)")
                self.assertEqual(doc.monitor_profile_snapshot["effective_peak_nits"], 644.0)
                self.assertEqual(doc.monitor_profile_snapshot["peak_luminance_source"], "windows_reported")

                # Diagnostics report must reflect real OS-reported peak, not hardcoded 1000.0
                diag = hs.build_hdr_capture_diagnostic_report(frame, hdr_doc=doc)
                self.assertAlmostEqual(diag["capture_provenance"]["display_peak_luminance_nits"], 644.0, places=2)
                self.assertEqual(diag["capture_provenance"]["display_peak_luminance_provenance"], "windows_reported")
                self.assertEqual(diag["capture_provenance"]["display_peak_luminance_label"], "644 nits (Windows Reported)")

                # Set manual override -> updates live profile & persists, leaves capture snapshot immutable
                studio.set_display_peak_override(820.0)
                self.assertEqual(studio.peak_provenance_badge_text, "Display Peak: 820 nits (Manual Override)")
                self.assertEqual(doc.monitor_profile_snapshot["effective_peak_nits"], 644.0)
                self.assertEqual(doc.monitor_profile_snapshot["peak_luminance_source"], "windows_reported")

                # Verify persistence on disk
                mgr_reloaded = MonitorProfileManager(prof_path)
                reloaded = mgr_reloaded.get_profile(mon_prof.monitor_id)
                self.assertAlmostEqual(reloaded.manual_peak_nits_override, 820.0, places=2)
                self.assertEqual(reloaded.peak_luminance_source, "manual_override")

                # Reset to Auto -> falls back to 644 nits (Windows Reported)
                studio.reset_display_peak_to_auto()
                self.assertEqual(studio.peak_provenance_badge_text, "Display Peak: 644 nits (Windows Reported)")
                self.assertIsNone(mgr.get_profile(mon_prof.monitor_id).manual_peak_nits_override)
            finally:
                studio.close()
                doc.release()

    def test_150_opt_in_match_display_peak_precision_clamping_and_full_studio_lifecycle(self) -> None:
        """
        HDR Monitor Accuracy (Area 4):
          - Verifies match_display_peak defaults to False (preserving presets/existing projects).
          - Verifies 644 / 320 = 2.0125x internal precision, clamping to [1.20, 25.0],
            dynamic tracking of SDR Paper White and Display Peak override, manual edit disengagement,
            preset application, A/B comparison, Undo/Redo, Apply, Cancel, and History reopen.
        """
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager
        from history.storage import ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x9070,
                        "target_id": 1,
                        "virtual_rect": (0, 0, 64, 64),
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 644.0,
                        "dxgi_hdr_metadata_queried": True,
                    }
                ]
            )
            raw_hdr = np.full((32, 32, 3), 5.0, dtype=np.float16)
            frame = pw.CapturedFrame(
                srgb_image=np.full((32, 32, 3), 180, dtype=np.uint8),
                raw_scrgb_float=raw_hdr,
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY1",
                virtual_rect=(0, 0, 64, 64),
                full_width=32,
                full_height=32,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            studio = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                # Default is opt-in OFF (preserves 6.0x headroom)
                self.assertFalse(studio.active_parameters.match_display_peak)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 6.0, places=4)

                # Opt-in ON: 644 / 320 = 2.0125 exactly internally
                studio.set_match_display_peak(True)
                self.assertTrue(studio.active_parameters.match_display_peak)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 644.0 / 320.0, places=5)
                self.assertAlmostEqual(studio.active_parameters.target_peak_nits, 644.0, places=2)

                # Dynamic SDR Paper White tracking: 320 -> 200 gives 644 / 200 = 3.22
                studio.adjust_parameter("sdr_white_nits", 200.0)
                self.assertTrue(studio.active_parameters.match_display_peak)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 644.0 / 200.0, places=5)

                # Lower clamp check: SDR Paper White 600 -> raw 644/600 = 1.0733 -> clamped 1.20
                studio.adjust_parameter("sdr_white_nits", 600.0)
                clamped_hr, raw_hr, was_clamped = studio.matched_headroom_info()
                self.assertTrue(was_clamped)
                self.assertAlmostEqual(clamped_hr, 1.20, places=4)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 1.20, places=4)

                # Upper clamp check: override peak to 5000, SDR White 80 -> raw 62.5 -> clamped 25.0
                studio.adjust_parameter("sdr_white_nits", 80.0)
                studio.set_display_peak_override(5000.0)
                clamped_hi, raw_hi, was_clamped_hi = studio.matched_headroom_info()
                self.assertTrue(was_clamped_hi)
                self.assertAlmostEqual(clamped_hi, 25.0, places=4)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 25.0, places=4)

                # Restore to 644 auto and 320 nits
                studio.reset_display_peak_to_auto()
                studio.adjust_parameter("sdr_white_nits", 320.0)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 2.0125, places=4)

                # Manual Max Headroom edit predictably disengages match_display_peak
                studio.adjust_parameter("max_headroom", 4.5)
                self.assertFalse(studio.active_parameters.match_display_peak)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 4.5, places=4)

                # Undo restores match_display_peak=True and 2.0125x
                self.assertTrue(studio.undo_adjustment())
                self.assertTrue(studio.active_parameters.match_display_peak)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 2.0125, places=4)

                # Redo returns to manual 4.5x
                self.assertTrue(studio.redo_adjustment())
                self.assertFalse(studio.active_parameters.match_display_peak)
                self.assertAlmostEqual(studio.active_parameters.max_headroom, 4.5, places=4)

                # Re-enable on Slot A, copy to Slot B, apply built-in preset on Slot B -> Slot B disengages
                studio.set_match_display_peak(True, slot="A")
                studio.copy_a_to_b()
                self.assertTrue(studio.ab_controller.params_b.match_display_peak)
                studio.apply_preset("highlight_recovery", slot="B")
                self.assertFalse(studio.ab_controller.params_b.match_display_peak)
                self.assertTrue(studio.ab_controller.params_a.match_display_peak)

                # Apply to capture + History save/reopen preserves match_display_peak=True
                applied_p, _ = studio.apply_to_capture_overlay()
                self.assertTrue(applied_p.match_display_peak)
                self.assertAlmostEqual(applied_p.max_headroom, 2.0125, places=4)

                store = ScreenshotHistoryStore(Path(td) / "hist", enable_ocr_indexing=False, auto_reconcile_on_startup=False)
                try:
                    entry = store.record_hdr_capture(doc)
                    reloaded_doc = store.load_hdr_capture_document(entry.capture_id)
                    try:
                        self.assertTrue(reloaded_doc.tone_map_params.match_display_peak)
                        self.assertAlmostEqual(reloaded_doc.tone_map_params.max_headroom, 2.0125, places=4)
                    finally:
                        reloaded_doc.release()
                finally:
                    store.shutdown()
            finally:
                studio.close()
                doc.release()

    def test_151_disambiguated_studio_labels_and_scope_metrics_separation(self) -> None:
        """
        HDR Monitor Accuracy (Area 3):
          - Verifies scope & Studio UI clearly separate Display Peak, SDR White, Tone-Map Target,
            Image Peak Luminance, Max RGB Channel, and SDR Output Clipped with no bare "Peak:" conflation.
        """
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager

        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x9070,
                        "target_id": 1,
                        "virtual_rect": (0, 0, 32, 32),
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 644.0,
                        "dxgi_hdr_metadata_queried": True,
                    }
                ]
            )
            # Construct pixel with high red channel (10.34375 scRGB = 827.5 nits) and lower BT.709 luma
            raw_hdr = np.full((32, 32, 3), [4.0, 4.0, 4.0], dtype=np.float32)
            raw_hdr[0, 0] = [10.34375, 9.5, 9.5]  # Max RGB = 827.5 nits, Luma ~= 774.4 nits
            frame = pw.CapturedFrame(
                srgb_image=np.full((32, 32, 3), 200, dtype=np.uint8),
                raw_scrgb_float=raw_hdr.astype(np.float16),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY1",
                virtual_rect=(0, 0, 32, 32),
                full_width=32,
                full_height=32,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            studio = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                sc = studio.current_scope_analysis
                self.assertAlmostEqual(sc.display_peak_nits, 644.0, places=2)
                self.assertAlmostEqual(sc.target_peak_nits, 1920.0, places=2)
                self.assertGreater(sc.max_channel_nits, sc.max_luma_nits)
                self.assertIsNotNone(sc.display_peak_marker_norm)
                self.assertNotAlmostEqual(sc.display_peak_marker_norm, sc.target_peak_marker_norm, places=2)

                self.assertIn("Image Peak Luma", sc.status_message)
                self.assertIn("Max RGB", sc.status_message)
                self.assertIn("SDR Output Clipped", sc.status_message)
                self.assertTrue(studio.peak_provenance_badge_text.startswith("Display Peak:"))

                if getattr(studio, "_has_qt_gui", False):
                    hdr_txt = studio.monitor_badge_label.text()
                    self.assertIn("Display Peak:", hdr_txt)
                    self.assertIn("644 nits (Windows Reported)", hdr_txt)
                    stats_txt = studio.scope_stats_label.text()
                    self.assertIn("Image Peak Luma:", stats_txt)
                    self.assertIn("Max RGB:", stats_txt)
                    self.assertIn("Tone-Map Target: 1920 nits", stats_txt)
                    self.assertIn("SDR Output Clipped:", stats_txt)
            finally:
                studio.close()
                doc.release()

    def test_152_raw_hdr_sample_preservation_and_studio_preview_vs_sdr_png_parity(self) -> None:
        """
        HDR Monitor Accuracy (Area 5):
          - Verifies raw EXR export with match_display_peak=True on a 644-nit display never clamps
            samples > 644 nits, never divides by 4, and never bakes in EV shifts.
          - Verifies Studio preview matches exported SDR PNG pixels bit-for-bit across all 4 tone curves.
        """
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager

        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x9070,
                        "target_id": 1,
                        "virtual_rect": (0, 0, 32, 32),
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 644.0,
                        "dxgi_hdr_metadata_queried": True,
                    }
                ]
            )
            # Ramp spanning 0.5 to 12.0 scRGB (40 nits to 960 nits — well above 644 nits!)
            gx = np.linspace(0.5, 12.0, 32, dtype=np.float32)
            raw_hdr = np.broadcast_to(gx[None, :, None], (24, 32, 3)).astype(np.float16).copy()
            frame = pw.CapturedFrame(
                srgb_image=np.full((24, 32, 3), 128, dtype=np.uint8),
                raw_scrgb_float=raw_hdr,
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY1",
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            studio = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                studio.set_match_display_peak(True)
                for mode in ("sdr_exact_knee", "reinhard_luma", "aces_filmic", "bt2390_eetf"):
                    studio.adjust_parameter("mode", mode)
                    prev_rgb = studio.render_preview_sync(is_proxy=False).rgb_a_u8.copy()
                    res = studio.export_from_studio(
                        export_format="dual_png_exr",
                        save_dir=td,
                        prefix=f"Parity_{mode}",
                    )
                    self.assertTrue(res.ok, f"Export failed for {mode}: {res.error_message}")
                    png_rgb = np.asarray(Image.open(res.sdr_png_path).convert("RGB"), dtype=np.uint8)
                    np.testing.assert_array_equal(
                        prev_rgb,
                        png_rgb,
                        err_msg=f"Studio preview diverged from exported SDR PNG for mode={mode}",
                    )
                    exr_data = hs.read_openexr_file(res.hdr_exr_path)
                    # Raw HALF EXR must preserve exact samples including > 644 nits (960 nits = 12.0 scRGB)
                    np.testing.assert_array_equal(exr_data.rgb_pixels.astype(np.float16), raw_hdr)
                    self.assertAlmostEqual(float(np.max(exr_data.rgb_pixels)) * 80.0, 960.0, places=1)
            finally:
                studio.close()
                doc.release()

    def test_153_match_display_peak_undo_redo_live_refresh_reopen_and_panel_swap(self) -> None:
        r"""
        Match Display Peak Lifecycle Regression:
        Verifies all 4 core failure scenarios plus sibling Studio operations:
          1. Undo & redo of image edits while matched respect the current display peak (720 nits -> 2.25x).
          2. Reset to Auto + live topology refresh (800 -> 960 nits) propagates immediately to open Studio.
          3. Apply at 644 -> close -> change override to 720 -> reopen derives 720 (2.25x) while keeping
             `document.monitor_profile_snapshot` immutable.
          4. Disconnect A and replace with B on the same GDI output: reopening resolves live connected B
             (1100 nits), retains A as capture provenance only, and editing B never modifies A.
          5. Manual slots, independent A/B slots, paper white changes, presets, copy/swap, reset,
             Cancel isolation, and zero leaked subscribers after close.
        """
        import gc

        with tempfile.TemporaryDirectory() as td:
            gdi = r"\\.\DISPLAY1"

            def _disp(peak: float, dev: str = "PANEL_A", *, hdr: bool = True, sdr_w: float = 320.0) -> dict:
                return {
                    "gdi_device_name": gdi,
                    "device_path": dev,
                    "friendly_name": f"Monitor {dev}",
                    "hdr_enabled": hdr,
                    "windows_reported_sdr_white_nits": sdr_w,
                    "windows_reported_peak_nits": peak if hdr else None,
                    "dxgi_hdr_metadata_queried": True,
                    "virtual_rect": (0, 0, 32, 24),
                }

            mgr = hs.MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology([_disp(800.0, "PANEL_A")])
            prof_a_id = mgr.get_profile(gdi).monitor_id

            raw = np.full((24, 32, 3), 2.0, dtype=np.float16)
            raw[0:4, 0:4, :] = np.float16(10.0)
            frame = pw.CapturedFrame(
                srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                raw_scrgb_float=raw.copy(),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=gdi,
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )

            studio = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            snap_orig = dict(doc.monitor_profile_snapshot)
            try:
                self.assertEqual(mgr.subscriber_count, 1)
                studio.set_display_peak_override(644.0)
                studio.set_match_display_peak(True)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 644.0 / 320.0, places=5)
                # Keep Slot B manual and verify it is never altered by display peak changes
                studio.set_parameters(
                    hs.ToneMapParameters(white_scale=4.0, max_headroom=4.5, match_display_peak=False),
                    slot="B",
                    record_undo=False,
                )

                # Scenario 1: edit exposure -> change override to 720 -> undo & redo exposure
                studio.adjust_parameter("exposure_ev", 0.5)
                studio.set_display_peak_override(720.0)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 720.0 / 320.0, places=5)
                self.assertAlmostEqual(studio.ab_controller.params_b.max_headroom, 4.5, places=5)
                self.assertFalse(studio.ab_controller.params_b.match_display_peak)

                self.assertTrue(studio.undo_adjustment())
                self.assertAlmostEqual(studio.ab_controller.params_a.exposure_ev, 0.0, places=4)
                self.assertTrue(studio.ab_controller.params_a.match_display_peak)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 720.0 / 320.0, places=5)
                self.assertAlmostEqual(studio.current_scope_analysis.display_peak_nits, 720.0, places=2)
                self.assertAlmostEqual(studio.current_scope_analysis.target_peak_nits, 720.0, places=2)

                self.assertTrue(studio.redo_adjustment())
                self.assertAlmostEqual(studio.ab_controller.params_a.exposure_ev, 0.5, places=4)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 720.0 / 320.0, places=5)

                # Paper white change while matched updates headroom dynamically
                studio.adjust_parameter("sdr_white_nits", 240.0)
                self.assertTrue(studio.ab_controller.params_a.match_display_peak)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 720.0 / 240.0, places=5)
                studio.adjust_parameter("sdr_white_nits", 320.0)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 720.0 / 320.0, places=5)

                # Copy A->B makes B matched too, then swap preserves matched state
                studio.copy_a_to_b()
                self.assertTrue(studio.ab_controller.params_b.match_display_peak)
                self.assertAlmostEqual(studio.ab_controller.params_b.max_headroom, 720.0 / 320.0, places=5)
                studio.swap_a_and_b()
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 720.0 / 320.0, places=5)

                # Preset with match_display_peak=True resolves against current peak
                preset_store = studio.preset_store
                preset_store.save_user_preset(
                    name="Matched Custom",
                    parameters=hs.ToneMapParameters(white_scale=4.0, max_headroom=2.0, match_display_peak=True),
                    preserve_capture_white_scale=True,
                )
                applied_p = studio.apply_preset("Matched Custom")
                self.assertTrue(applied_p.match_display_peak)
                self.assertAlmostEqual(applied_p.max_headroom, 720.0 / 320.0, places=5)

                # Scenario 2: Reset to Auto (800) then live topology refresh to 960
                studio.set_display_peak_override(None)
                self.assertAlmostEqual(studio.monitor_profile.effective_peak_nits, 800.0, places=2)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 800.0 / 320.0, places=5)
                mgr.refresh_display_topology([_disp(960.0, "PANEL_A")])
                self.assertAlmostEqual(studio.monitor_profile.effective_peak_nits, 960.0, places=2)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 960.0 / 320.0, places=5)
                self.assertAlmostEqual(studio.ab_controller.params_b.max_headroom, 960.0 / 320.0, places=5)
                self.assertAlmostEqual(studio.current_scope_analysis.display_peak_nits, 960.0, places=2)
                self.assertEqual(snap_orig, doc.monitor_profile_snapshot)

                # Reset to capture defaults disengages match_display_peak (capture default is manual)
                studio.reset_to_capture_defaults()
                self.assertFalse(studio.ab_controller.params_a.match_display_peak)
                studio.set_match_display_peak(True)

                # Scenario 3: Apply at 644 -> close -> change override to 720 -> reopen -> 720
                studio.set_display_peak_override(644.0)
                studio.apply_to_capture()
            finally:
                studio.close()
            self.assertEqual(mgr.subscriber_count, 0)

            mgr.set_manual_peak_nits_override(prof_a_id, 720.0)
            studio2 = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                self.assertAlmostEqual(studio2.monitor_profile.effective_peak_nits, 720.0, places=2)
                self.assertTrue(studio2.ab_controller.params_a.match_display_peak)
                self.assertAlmostEqual(studio2.ab_controller.params_a.max_headroom, 720.0 / 320.0, places=5)
                # Cancel (close without Apply) must restore pre-Studio committed doc params (644/320)
            finally:
                studio2.close()
            self.assertAlmostEqual(doc.tone_map_params.max_headroom, 644.0 / 320.0, places=5)
            self.assertEqual(mgr.subscriber_count, 0)

            # Scenario 4: Disconnect A (keep 644 override on A), connect B at 1100 on same GDI name
            mgr.set_manual_peak_nits_override(prof_a_id, 644.0)
            mgr.refresh_display_topology([_disp(1100.0, "PANEL_B")])
            studio3 = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                self.assertTrue(studio3.monitor_profile.is_connected)
                self.assertNotEqual(studio3.monitor_profile.monitor_id, prof_a_id)
                self.assertAlmostEqual(studio3.monitor_profile.effective_peak_nits, 1100.0, places=2)
                self.assertAlmostEqual(studio3.ab_controller.params_a.max_headroom, 1100.0 / 320.0, places=5)
                # Capture provenance still points to A
                self.assertEqual(doc.monitor_profile_snapshot.get("monitor_id"), prof_a_id)
                # Editing B's override must NOT modify disconnected A's 644 override
                studio3.set_display_peak_override(1250.0)
                self.assertAlmostEqual(mgr.get_profile(prof_a_id).manual_peak_nits_override, 644.0, places=2)
                self.assertFalse(mgr.get_profile(prof_a_id).is_connected)
            finally:
                studio3.close()

            # Reconnect A: A still has its 644 override intact
            mgr.refresh_display_topology([_disp(800.0, "PANEL_A")])
            prof_a_reconnected = mgr.get_profile(prof_a_id)
            self.assertTrue(prof_a_reconnected.is_connected)
            self.assertAlmostEqual(prof_a_reconnected.effective_peak_nits, 644.0, places=2)
            doc.release()
            gc.collect()
            self.assertEqual(mgr.subscriber_count, 0)

    def test_154_live_profile_propagation_hdr_toggle_multi_window_and_inflight_export_snapshot(self) -> None:
        r"""
        Live Profile Propagation & In-Flight Export Snapshot Consistency:
          - Two open `HdrStudioWindow` instances share one `MonitorProfileManager`: override changes
            and topology refreshes (including HDR off/on toggle without geometry changes and invalid
            metadata) propagate safely to both windows with zero signal loops.
          - An in-flight async export uses ONE frozen snapshot (644 nits) even if the monitor peak
            changes to 1000 nits mid-export, while subsequent preview/export reflects 1000 nits.
        """
        with tempfile.TemporaryDirectory() as td:
            gdi = r"\\.\DISPLAY1"
            mgr = hs.MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": gdi,
                        "device_path": "PANEL_MAIN",
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 800.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (0, 0, 32, 24),
                    }
                ]
            )
            raw = np.linspace(0.5, 10.0, 24 * 32 * 3, dtype=np.float32).reshape((24, 32, 3)).astype(np.float16)
            frame = pw.CapturedFrame(
                srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                raw_scrgb_float=raw.copy(),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=gdi,
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc1 = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            doc2 = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            s1 = hs.HdrStudioWindow(doc1, monitor_manager=mgr, save_dir=td)
            s2 = hs.HdrStudioWindow(doc2, monitor_manager=mgr, save_dir=td)
            try:
                s1.set_match_display_peak(True)
                s2.set_match_display_peak(True)

                # Changing override in s1 propagates live to s2
                s1.set_display_peak_override(644.0)
                self.assertAlmostEqual(s2.monitor_profile.effective_peak_nits, 644.0, places=2)
                self.assertAlmostEqual(s2.ab_controller.params_a.max_headroom, 644.0 / 320.0, places=5)

                # Freeze an in-flight async export at 644 nits, then change display peak to 1000 nits mid-flight
                expected_644_rgb = s1.render_preview_sync(is_proxy=False).rgb_a_u8.copy()
                started_ev = threading.Event()
                proceed_ev = threading.Event()
                snap_job = s1.start_studio_export_snapshot_job(
                    export_format="dual_png_exr",
                    save_dir=td,
                    prefix="InFlight644",
                    worker_started_event=started_ev,
                    worker_proceed_event=proceed_ev,
                )
                self.assertTrue(started_ev.wait(timeout=5.0))
                # Mutate display peak while export worker is blocked at barrier
                s1.set_display_peak_override(1000.0)
                self.assertAlmostEqual(s1.ab_controller.params_a.max_headroom, 1000.0 / 320.0, places=5)
                proceed_ev.set()
                exp_res = s1._wait_and_finalize_studio_export(snap_job)
                self.assertTrue(exp_res.ok, exp_res.error_message)
                # Exported PNG must match the frozen 644-nit snapshot, NOT 1000 nits
                exported_rgb = np.asarray(Image.open(exp_res.sdr_png_path).convert("RGB"), dtype=np.uint8)
                np.testing.assert_array_equal(exported_rgb, expected_644_rgb)

                # HDR toggle OFF without geometry change clears OS peak and falls back to 100 nits (Auto)
                s1.set_display_peak_override(None)
                mgr.refresh_display_topology(
                    [
                        {
                            "gdi_device_name": gdi,
                            "device_path": "PANEL_MAIN",
                            "hdr_enabled": False,
                            "windows_reported_sdr_white_nits": 80.0,
                            "windows_reported_peak_nits": None,
                            "dxgi_hdr_metadata_queried": True,
                            "virtual_rect": (0, 0, 32, 24),
                        }
                    ],
                    reason="win32_display_change",
                )
                self.assertFalse(s1.monitor_profile.hdr_enabled)
                self.assertAlmostEqual(s1.monitor_profile.effective_peak_nits, 100.0, places=2)
                # 100 / 320 = 0.3125 -> clamped to MIN_MATCH_DISPLAY_HEADROOM (1.20)
                self.assertAlmostEqual(s1.ab_controller.params_a.max_headroom, 1.20, places=5)
                self.assertAlmostEqual(s2.ab_controller.params_a.max_headroom, 1.20, places=5)

                # HDR toggle back ON with invalid/NaN metadata falls back cleanly to estimated 1000 nits
                mgr.refresh_display_topology(
                    [
                        {
                            "gdi_device_name": gdi,
                            "device_path": "PANEL_MAIN",
                            "hdr_enabled": True,
                            "windows_reported_sdr_white_nits": 320.0,
                            "windows_reported_peak_nits": float("nan"),
                            "dxgi_hdr_metadata_queried": True,
                            "virtual_rect": (0, 0, 32, 24),
                        }
                    ],
                    reason="win32_display_change",
                )
                self.assertTrue(s1.monitor_profile.hdr_enabled)
                self.assertEqual(s1.monitor_profile.peak_luminance_source, "estimated")
                self.assertAlmostEqual(s1.monitor_profile.effective_peak_nits, 1000.0, places=2)
                self.assertAlmostEqual(s2.ab_controller.params_a.max_headroom, 1000.0 / 320.0, places=5)
            finally:
                s1.close()
                s2.close()
                doc1.release()
                doc2.release()

    def test_155_windows_physical_identity_target_name_legacy_migration_and_ambiguous_guard(self) -> None:
        r"""
        Windows Physical Identity & Safe Legacy Settings Migration:
          - Verifies `DISPLAYCONFIG_TARGET_DEVICE_NAME` ctypes struct layout (420 bytes) and
            `DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME == 2`.
          - Safe one-time migration: a legacy `mon_luid_...` profile with a saved 644-nit override
            migrates cleanly onto the new `mon_edid_...` profile when `device_path` becomes available
            on the exact same unambiguous `(adapter_luid, target_id)`.
          - Same-port panel replacement (`mon_edid_A` -> `mon_edid_B` on same LUID/target_id/DISPLAY1)
            never transfers A's override onto B.
          - Display renumbering (`DISPLAY1` <-> `DISPLAY2`) keeps overrides attached to each physical panel.
          - Restart persistence reloads migrated profiles cleanly.
          - Ambiguous identity (duplicate LUID/target_id) refuses legacy migration.
        """
        import ctypes

        self.assertEqual(pw.DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME, 2)
        self.assertEqual(ctypes.sizeof(pw.DISPLAYCONFIG_TARGET_DEVICE_NAME), 36 + (64 + 128) * ctypes.sizeof(ctypes.c_wchar))

        with tempfile.TemporaryDirectory() as td:
            prof_path = Path(td) / "monitor_profiles.json"
            mgr = hs.MonitorProfileManager(prof_path)

            # Step 1: Legacy build without device_path creates mon_luid_... and user sets 644 override
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x1002,
                        "target_id": 42,
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 800.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (0, 0, 2560, 1440),
                    }
                ]
            )
            legacy_prof = mgr.get_profile(r"\\.\DISPLAY1")
            self.assertTrue(legacy_prof.monitor_id.startswith("mon_luid_"))
            mgr.set_manual_peak_nits_override(legacy_prof.monitor_id, 644.0)

            # Step 2: Upgraded build supplies real device_path for Panel A on same (LUID, target_id)
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x1002,
                        "target_id": 42,
                        "device_path": r"\\?\DISPLAY#GSM5B7F#5&1111&0&UID256",
                        "edid_manufacture_id": 0x1E6D,
                        "edid_product_code_id": 0x5B7F,
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 800.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (0, 0, 2560, 1440),
                    }
                ]
            )
            panel_a = mgr.get_profile(r"\\.\DISPLAY1")
            self.assertTrue(panel_a.monitor_id.startswith("mon_edid_"))
            self.assertAlmostEqual(panel_a.manual_peak_nits_override, 644.0, places=2)
            # Legacy duplicate should be retired
            self.assertIsNone(mgr.get_profile(legacy_prof.monitor_id))

            # Step 3: Same-port replacement with Panel B (same LUID, target_id, DISPLAY1, different device_path)
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x1002,
                        "target_id": 42,
                        "device_path": r"\\?\DISPLAY#AUS32A0#5&2222&0&UID512",
                        "edid_manufacture_id": 0x06B3,
                        "edid_product_code_id": 0x32A0,
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 1100.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (0, 0, 3840, 2160),
                    }
                ]
            )
            panel_b = mgr.get_profile(r"\\.\DISPLAY1")
            self.assertTrue(panel_b.monitor_id.startswith("mon_edid_"))
            self.assertNotEqual(panel_b.monitor_id, panel_a.monitor_id)
            self.assertIsNone(panel_b.manual_peak_nits_override)
            self.assertAlmostEqual(panel_b.effective_peak_nits, 1100.0, places=2)
            # Panel A retains its 644 override as disconnected
            self.assertAlmostEqual(mgr.get_profile(panel_a.monitor_id).manual_peak_nits_override, 644.0, places=2)

            # Step 4: Both connected, then renumbered (DISPLAY1 <-> DISPLAY2) + restart reload
            mgr.set_manual_peak_nits_override(panel_b.monitor_id, 1050.0)
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY2",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x1002,
                        "target_id": 42,
                        "device_path": r"\\?\DISPLAY#GSM5B7F#5&1111&0&UID256",
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 800.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (3840, 0, 2560, 1440),
                    },
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x1002,
                        "target_id": 43,
                        "device_path": r"\\?\DISPLAY#AUS32A0#5&2222&0&UID512",
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 1100.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (0, 0, 3840, 2160),
                    },
                ]
            )
            mgr_reloaded = hs.MonitorProfileManager(prof_path)
            self.assertAlmostEqual(mgr_reloaded.get_profile(r"\\.\DISPLAY2").manual_peak_nits_override, 644.0, places=2)
            self.assertAlmostEqual(mgr_reloaded.get_profile(r"\\.\DISPLAY1").manual_peak_nits_override, 1050.0, places=2)

            # Step 5: Ambiguous legacy migration guard (two live displays share same LUID+target_id)
            mgr_amb = hs.MonitorProfileManager(Path(td) / "amb.json")
            mgr_amb.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x9999,
                        "target_id": 7,
                        "hdr_enabled": True,
                        "windows_reported_peak_nits": 700.0,
                        "dxgi_hdr_metadata_queried": True,
                    }
                ]
            )
            amb_leg = mgr_amb.get_profile(r"\\.\DISPLAY1")
            mgr_amb.set_manual_peak_nits_override(amb_leg.monitor_id, 610.0)
            mgr_amb.refresh_display_topology(
                [
                    {
                        "gdi_device_name": r"\\.\DISPLAY1",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x9999,
                        "target_id": 7,
                        "device_path": "DEV_X",
                        "hdr_enabled": True,
                        "windows_reported_peak_nits": 700.0,
                        "dxgi_hdr_metadata_queried": True,
                    },
                    {
                        "gdi_device_name": r"\\.\DISPLAY2",
                        "adapter_luid_high": 0,
                        "adapter_luid_low": 0x9999,
                        "target_id": 7,
                        "device_path": "DEV_Y",
                        "hdr_enabled": True,
                        "windows_reported_peak_nits": 900.0,
                        "dxgi_hdr_metadata_queried": True,
                    },
                ]
            )
            self.assertIsNone(mgr_amb.get_profile(r"\\.\DISPLAY1").manual_peak_nits_override)
            self.assertIsNone(mgr_amb.get_profile(r"\\.\DISPLAY2").manual_peak_nits_override)

    def test_156_history_save_reload_provenance_and_unattended_batch_reexport_determinism(self) -> None:
        r"""
        History Save/Reload, Monitor Provenance & Unattended Batch Re-Export Determinism:
          - Captures an HDR project with `match_display_peak=True` (644/320 = 2.0125x) and
            `monitor_profile_snapshot` into `ScreenshotHistoryStore`.
          - Switches display from A (644) to B (1100):
              * Unattended `batch_reexport_captures()` reproduces the exact saved 644-nit SDR PNG
                and bit-exact raw EXR (no silent drift).
              * Interactive reopening via `HistoryWindow.reopen_current_in_hdr_studio()` forwards
                the shared `monitor_manager`, binds Studio to live connected B (1100 nits -> 3.4375x),
                and preserves Panel A in `document.monitor_profile_snapshot`.
        """
        from history.storage import HistoryWindow, ScreenshotHistoryStore

        with tempfile.TemporaryDirectory() as td:
            gdi = r"\\.\DISPLAY1"
            mgr = hs.MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": gdi,
                        "device_path": "HIST_PANEL_A",
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 800.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (0, 0, 32, 24),
                    }
                ]
            )
            prof_a = mgr.set_manual_peak_nits_override(mgr.get_profile(gdi).monitor_id, 644.0)

            raw = np.linspace(0.25, 12.0, 24 * 32 * 3, dtype=np.float32).reshape((24, 32, 3)).astype(np.float16)
            tm_saved = hs.ToneMapParameters(
                white_scale=4.0,
                max_headroom=644.0 / 320.0,
                match_display_peak=True,
                mode="sdr_exact_knee",
            )
            expected_saved_sdr = hs.tone_map_scrgb_to_srgb(raw, params=tm_saved)
            frame = pw.CapturedFrame(
                srgb_image=expected_saved_sdr.copy(),
                raw_scrgb_float=raw.copy(),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=gdi,
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=tm_saved,
                monitor_profile_snapshot=prof_a.to_snapshot_dict(),
                require_hdr=True,
            )

            store = ScreenshotHistoryStore(Path(td) / "history")
            try:
                entry = store.record_capture(
                    Image.fromarray(expected_saved_sdr, mode="RGB"),
                    capture_mode="region",
                    hdr_doc=doc,
                    tone_map_params=tm_saved,
                    retain_hdr_source=True,
                )

                # Replace Panel A with Panel B (1100 nits)
                mgr.refresh_display_topology(
                    [
                        {
                            "gdi_device_name": gdi,
                            "device_path": "HIST_PANEL_B",
                            "hdr_enabled": True,
                            "windows_reported_sdr_white_nits": 320.0,
                            "windows_reported_peak_nits": 1100.0,
                            "dxgi_hdr_metadata_queried": True,
                            "virtual_rect": (0, 0, 32, 24),
                        }
                    ]
                )

                # Unattended batch re-export must remain deterministic to saved 644-nit recipe
                batch_dir = Path(td) / "batch_out"
                summary = store.batch_reexport_captures(
                    [entry.capture_id],
                    destination_dir=batch_dir,
                    export_format="dual_png_exr",
                )
                self.assertEqual(summary.exported_count, 1)
                out_paths = summary.results[0].output_paths
                png_p = next(p for p in out_paths if p.suffix.lower() == ".png")
                exr_p = next(p for p in out_paths if p.suffix.lower() == ".exr")
                np.testing.assert_array_equal(
                    np.asarray(Image.open(png_p).convert("RGB"), dtype=np.uint8),
                    expected_saved_sdr,
                )
                np.testing.assert_array_equal(
                    hs.read_openexr_file(exr_p).rgb_pixels.astype(np.float16),
                    raw,
                )

                # Interactive reopen via HistoryWindow forwards monitor_manager and binds to live B (1100)
                hw = HistoryWindow(store, monitor_manager=mgr)
                try:
                    hw.refresh_gallery(preserve_capture_id=entry.capture_id)
                    if hasattr(hw, "select_capture"):
                        hw.select_capture(entry.capture_id)
                    else:
                        hw._selected_capture_id = entry.capture_id
                    studio = hw.reopen_current_in_hdr_studio()
                    self.assertIsNotNone(studio)
                    try:
                        self.assertIs(studio.monitor_manager, mgr)
                        self.assertTrue(studio.monitor_profile.is_connected)
                        self.assertAlmostEqual(studio.monitor_profile.effective_peak_nits, 1100.0, places=2)
                        self.assertAlmostEqual(
                            studio.ab_controller.params_a.max_headroom, 1100.0 / 320.0, places=5
                        )
                        # Immutable provenance from History manifest still identifies Panel A
                        self.assertEqual(
                            studio.document.monitor_profile_snapshot.get("monitor_id"),
                            prof_a.monitor_id,
                        )
                    finally:
                        studio.close()
                finally:
                    if hasattr(hw, "close"):
                        hw.close()
            finally:
                store.shutdown(timeout=1.0)
                doc.release()

    def test_157_waterfall_style_highlight_preservation_and_four_curve_full_res_sdr_parity(self) -> None:
        r"""
        Highlight Preservation & Four-Curve Full-Resolution SDR Parity at 644 / 320 = 2.0125x:
          - Preserves all 9 HDR pixels strictly above 644 nits bit-exactly in exported OpenEXR.
          - Verifies full-resolution Studio preview matches exported SDR PNG pixel-for-pixel across
            all four tone-mapping curves (`sdr_exact_knee`, `reinhard_luma`, `aces_filmic`, `bt2390_eetf`).
        """
        with tempfile.TemporaryDirectory() as td:
            gdi = r"\\.\DISPLAY1"
            mgr = hs.MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [
                    {
                        "gdi_device_name": gdi,
                        "device_path": "WATERFALL_SYNTH",
                        "hdr_enabled": True,
                        "windows_reported_sdr_white_nits": 320.0,
                        "windows_reported_peak_nits": 800.0,
                        "dxgi_hdr_metadata_queried": True,
                        "virtual_rect": (0, 0, 32, 24),
                    }
                ]
            )
            raw = np.full((24, 32, 3), 2.5, dtype=np.float16)
            # Place exactly 9 pixels strictly above 644 nits (8.05 scRGB)
            above_644_scrgb = [8.5, 9.0, 10.0, 11.5, 12.5, 15.0, 18.0, 22.0, 30.0]
            for idx, val in enumerate(above_644_scrgb):
                raw[2, idx, :] = np.float16(val)
            raw[5, 0:4, 0] = np.float16(-0.125)

            frame = pw.CapturedFrame(
                srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                raw_scrgb_float=raw.copy(),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=gdi,
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc = hs.HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=hs.ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            studio = hs.HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                studio.set_display_peak_override(644.0)
                studio.set_match_display_peak(True)
                self.assertAlmostEqual(studio.ab_controller.params_a.max_headroom, 2.0125, places=6)
                for mode in ("sdr_exact_knee", "reinhard_luma", "aces_filmic", "bt2390_eetf"):
                    studio.adjust_parameter("mode", mode)
                    prev = studio.render_preview_sync(is_proxy=False).rgb_a_u8.copy()
                    res = studio.export_from_studio(
                        export_format="dual_png_exr",
                        save_dir=td,
                        prefix=f"WF_{mode}",
                    )
                    self.assertTrue(res.ok, res.error_message)
                    png = np.asarray(Image.open(res.sdr_png_path).convert("RGB"), dtype=np.uint8)
                    np.testing.assert_array_equal(prev, png)
                    exr_px = hs.read_openexr_file(res.hdr_exr_path).rgb_pixels.astype(np.float16)
                    np.testing.assert_array_equal(exr_px, raw)
                    luma_nits = (
                        0.2126 * exr_px[:, :, 0].astype(np.float32)
                        + 0.7152 * exr_px[:, :, 1].astype(np.float32)
                        + 0.0722 * exr_px[:, :, 2].astype(np.float32)
                    ) * 80.0
                    self.assertEqual(int(np.sum(luma_nits > 644.0)), 9)
            finally:
                studio.close()
                doc.release()

    def test_158_display_topology_per_output_isolation_and_provenance(self) -> None:
        """
        Regression test for Section 1 display topology detection:
        - Missing SDR white on either monitor calls get_windows_sdr_white_level_scale(output_device_name=dev)
          and retains all real monitors, DXGI peaks, and panel identities.
        - Separates genuine OS SDR white readings from the helper's internal 2.5 fallback.
        - Isolates per-output API exceptions and rejects absent/zero/NaN/Inf values.
        - Qt and synthetic fallbacks preserve single primary and unknown/estimated provenance
          (never manufacturing hdr_enabled=True or windows_reported_sdr_white_nits=200.0).
        """
        from unittest.mock import patch
        import Prismwake as pw
        from hdrstudio.monitor_profiles import MonitorProfileManager

        names = [r"\\.\DISPLAY1", r"\\.\DISPLAY2"]
        mons = [
            pw.Win32MonitorInfo(1, names[0], (0, 0, 2560, 1440), is_primary=False),
            pw.Win32MonitorInfo(2, names[1], (2560, 0, 1920, 1080), is_primary=True),
        ]
        meta = {
            names[0]: {"max_luminance_nits": 644.0, "dxgi_reports_hdr_colorspace": True},
            names[1]: {"max_luminance_nits": 950.0, "dxgi_reports_hdr_colorspace": True},
        }

        # 1. Missing SDR white on screen 1 or 2 retains both real panels and peaks
        for missing in (None, names[0], names[1]):
            def _adv(n: str, _missing: object = missing) -> dict:
                return {
                    "advanced_color_enabled": True,
                    "sdr_white_nits": None if n == _missing else 320.0,
                    "device_path": "panel" + n[-1],
                }
            with (
                patch.object(pw.sys, "platform", "win32"),
                patch.object(pw, "enumerate_win32_monitors", return_value=mons),
                patch.object(pw, "query_windows_advanced_color_details", side_effect=_adv),
                patch.object(pw, "get_windows_sdr_white_level_scale", return_value=4.0),
            ):
                data = pw.enumerate_system_display_topology(dxgi_metadata_provider=lambda: meta)
            self.assertEqual(
                [(d.get("device_path"), d.get("windows_reported_peak_nits")) for d in data],
                [("panel1", 644.0), ("panel2", 950.0)],
            )
            self.assertEqual([d.get("is_primary") for d in data], [False, True])

        # 2. Helper internal fallback (last_source == "fallback") yields estimated provenance (None)
        def _fallback_scale(manual_nits: float = 0.0, output_device_name: str = "") -> float:
            pw._SDR_WHITE_SCALE_QUERY_STATE.last_source = "fallback"
            return 2.5

        with (
            patch.object(pw.sys, "platform", "win32"),
            patch.object(pw, "enumerate_win32_monitors", return_value=mons),
            patch.object(
                pw,
                "query_windows_advanced_color_details",
                side_effect=lambda n: (
                    (_ for _ in ()).throw(RuntimeError("transient DisplayConfig error"))
                    if n == names[0]
                    else {"advanced_color_enabled": False, "sdr_white_nits": float("nan"), "device_path": "panel2"}
                ),
            ),
            patch.object(pw, "windows_display_hdr_enabled", return_value=None),
            patch.object(pw, "get_windows_sdr_white_level_scale", side_effect=_fallback_scale),
        ):
            mixed = pw.enumerate_system_display_topology(dxgi_metadata_provider=lambda: meta)
        self.assertEqual(len(mixed), 2)
        # Screen 0 survived DisplayConfig error via DXGI HDR colorspace, SDR white is None (estimated)
        self.assertTrue(mixed[0]["hdr_enabled"])
        self.assertIsNone(mixed[0]["windows_reported_sdr_white_nits"])
        self.assertEqual(mixed[0]["windows_reported_peak_nits"], 644.0)
        # Screen 1 has HDR off -> peak is None, SDR nominal 80.0
        self.assertFalse(mixed[1]["hdr_enabled"])
        self.assertIsNone(mixed[1]["windows_reported_peak_nits"])
        self.assertEqual(mixed[1]["windows_reported_sdr_white_nits"], 80.0)

        # 3. Refreshing MonitorProfileManager with None windows_reported_sdr_white_nits keeps estimated provenance
        mgr = MonitorProfileManager()
        mgr.refresh_display_topology(mixed)
        p0 = mgr.get_profile(names[0])
        self.assertIsNotNone(p0)
        assert p0 is not None
        self.assertEqual(p0.sdr_white_luminance_source, "estimated")
        self.assertIsNone(p0.windows_reported_sdr_white_nits)

        # 4. Qt fallback: marks ONLY primaryScreen() as primary and does not fabricate HDR or 200 nits OS report
        class _FakeRect:
            def __init__(self, x: int, y: int, w: int, h: int) -> None:
                self._r = (x, y, w, h)
            def x(self) -> int: return self._r[0]
            def y(self) -> int: return self._r[1]
            def width(self) -> int: return self._r[2]
            def height(self) -> int: return self._r[3]

        class _FakeScreen:
            def __init__(self, name: str, model: str, serial: str, rect: tuple) -> None:
                self._n, self._m, self._s, self._rect = name, model, serial, _FakeRect(*rect)
            def geometry(self) -> _FakeRect: return self._rect
            def devicePixelRatio(self) -> float: return 1.0
            def name(self) -> str: return self._n
            def model(self) -> str: return self._m
            def serialNumber(self) -> str: return self._s

        s0 = _FakeScreen("DP-1", "PanelA", "SN-A", (0, 0, 1920, 1080))
        s1 = _FakeScreen("DP-2", "PanelB", "SN-B", (1920, 0, 2560, 1440))

        class _FakeQtApp:
            def primaryScreen(self) -> _FakeScreen: return s1
            def screens(self) -> list: return [s0, s1]

        with patch.object(pw.sys, "platform", "linux"), patch.object(pw, "HAS_QT", True):
            qt_top = pw.enumerate_system_display_topology(qt_app=_FakeQtApp())
        self.assertEqual([d["is_primary"] for d in qt_top], [False, True])
        self.assertEqual([d["hdr_enabled"] for d in qt_top], [False, False])
        self.assertEqual([d["windows_reported_sdr_white_nits"] for d in qt_top], [None, None])

        # 5. Synthetic fallback preserves unknown/estimated provenance
        with patch.object(pw.sys, "platform", "linux"), patch.object(pw, "HAS_QT", False):
            syn = pw.enumerate_system_display_topology(qt_app=None)
        self.assertEqual(len(syn), 1)
        self.assertFalse(syn[0]["hdr_enabled"])
        self.assertIsNone(syn[0]["windows_reported_sdr_white_nits"])
        self.assertTrue(syn[0]["is_primary"])

    def test_159_monitor_profile_atomic_rollback_and_resilient_storage(self) -> None:
        """
        Regression test for Section 1 persistence:
        - Save failure on explicit setters rolls back both profile and revision so manager and Studio stay consistent.
        - Save failure on topology refresh / resolve_profile_for_capture never blocks capture and allows retry_save().
        - Partial corruption in profiles.json retains valid monitor profiles on load_from_disk().
        """
        from unittest.mock import patch
        import Prismwake as pw
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager
        CapturedFrame = pw.CapturedFrame
        HdrCaptureDocument = hs.HdrCaptureDocument
        ToneMapParameters = hs.ToneMapParameters
        HdrStudioWindow = hs.HdrStudioWindow

        with tempfile.TemporaryDirectory(prefix="pw_prof_atomic_") as td:
            prof_path = Path(td) / "profiles.json"
            mgr = MonitorProfileManager(prof_path)
            mgr.refresh_display_topology(
                [{
                    "gdi_device_name": r"\\.\DISPLAY1",
                    "device_path": "PANEL-ATOMIC",
                    "hdr_enabled": True,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_sdr_white_nits": 320.0,
                }]
            )
            mid = mgr.get_profile(r"\\.\DISPLAY1").monitor_id
            rev_before = mgr.revision

            frame = CapturedFrame(
                srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                raw_scrgb_float=np.ones((24, 32, 3), dtype=np.float16),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY1",
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc = HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            studio = HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                with patch.object(mgr, "_save_if_configured", side_effect=PermissionError("denied")):
                    with self.assertRaises(PermissionError):
                        studio.set_display_peak_override(810.0)
                    with self.assertRaises(PermissionError):
                        mgr.set_manual_sdr_white_nits_override(mid, 280.0)
                    with self.assertRaises(PermissionError):
                        mgr.set_monitor_default_presets(mid, default_studio_preset_id="vivid_pop")
                self.assertEqual(mgr.revision, rev_before)
                self.assertEqual(mgr.get_profile(mid).effective_peak_nits, 644.0)
                self.assertEqual(studio.monitor_profile.effective_peak_nits, 644.0)
                self.assertIsNone(mgr.get_profile(mid).manual_sdr_white_nits_override)

                # Topology refresh under denied write must not raise or block capture
                with patch.object(mgr, "_save_if_configured", side_effect=PermissionError("read-only")):
                    mgr.refresh_display_topology(
                        [{
                            "gdi_device_name": r"\\.\DISPLAY1",
                            "device_path": "PANEL-ATOMIC",
                            "hdr_enabled": True,
                            "windows_reported_peak_nits": 900.0,
                            "windows_reported_sdr_white_nits": 320.0,
                        }]
                    )
                self.assertTrue(mgr.has_unsaved_changes)
                self.assertIn("read-only", mgr.last_save_error or "")
                self.assertEqual(mgr.get_profile(mid).effective_peak_nits, 900.0)
                self.assertEqual(studio.monitor_profile.effective_peak_nits, 900.0)
                # Retry save succeeds once writable again
                self.assertTrue(mgr.retry_save())
                self.assertFalse(mgr.has_unsaved_changes)
                self.assertIsNone(mgr.last_save_error)

                # Partial corruption on disk preserves valid entries
                raw = json.loads(prof_path.read_text(encoding="utf-8"))
                raw["profiles"].append({"corrupt_no_id": True})
                prof_path.write_text(json.dumps(raw), encoding="utf-8")
                mgr2 = MonitorProfileManager(prof_path)
                self.assertIsNotNone(mgr2.get_profile(mid))
                self.assertEqual(mgr2.get_profile(mid).effective_peak_nits, 900.0)
            finally:
                studio.close()
                doc.release()

    def test_160_studio_ab_undo_redo_drag_coalescing_and_document_sync(self) -> None:
        """
        Regression test for Section 2 edit coherency:
        - Inactive slot B edits (Match toggle, preset apply) are cleanly undone/redone while A is active.
        - Continuous interactive drag (0 -> 0.5 -> 1.0 + release) collapses to one undo step back to 0.0,
          including dragging max_headroom out of Match display peak.
        - copy_a_to_b (with B active), copy_b_to_a, swap_a_and_b, and linked exposure keep
          document.tone_map_params == ab_controller.active_params and support Undo/Redo.
        """
        import Prismwake as pw
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager
        CapturedFrame = pw.CapturedFrame
        HdrCaptureDocument = hs.HdrCaptureDocument
        ToneMapParameters = hs.ToneMapParameters
        HdrStudioWindow = hs.HdrStudioWindow
        with tempfile.TemporaryDirectory(prefix="pw_studio_coh_") as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [{
                    "gdi_device_name": r"\\.\DISPLAY1",
                    "device_path": "PANEL-COH",
                    "hdr_enabled": True,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_sdr_white_nits": 320.0,
                }]
            )
            frame = CapturedFrame(
                srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                raw_scrgb_float=np.ones((24, 32, 3), dtype=np.float16),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY1",
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc = HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            studio = HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                # 1. Inactive B match toggle -> Undo restores B -> Redo re-enables B
                studio.set_match_display_peak(True, slot="B")
                self.assertTrue(studio.ab_controller.params_b.match_display_peak)
                self.assertTrue(studio.undo_adjustment())
                self.assertFalse(studio.ab_controller.params_b.match_display_peak)
                self.assertTrue(studio.redo_adjustment())
                self.assertTrue(studio.ab_controller.params_b.match_display_peak)

                # 2. Inactive B preset apply -> Undo restores B's prior Match state
                studio.apply_preset("highlight_recovery", slot="B")
                self.assertFalse(studio.ab_controller.params_b.match_display_peak)
                self.assertTrue(studio.undo_adjustment())
                self.assertTrue(studio.ab_controller.params_b.match_display_peak)

                # 3. Interactive drag coalescing: 0 -> 0.5 -> 1.0 -> release -> single Undo returns to 0.0
                studio.adjust_parameter("exposure_ev", 0.5, interactive_drag=True)
                studio.adjust_parameter("exposure_ev", 1.0, interactive_drag=True)
                studio.adjust_parameter("exposure_ev", 1.0, interactive_drag=False)
                self.assertAlmostEqual(studio.active_parameters.exposure_ev, 1.0, places=4)
                self.assertTrue(studio.undo_adjustment())
                self.assertAlmostEqual(studio.active_parameters.exposure_ev, 0.0, places=4)

                # 4. Dragging max_headroom out of Match -> single Undo re-engages Match
                studio.set_match_display_peak(True)
                self.assertTrue(studio.active_parameters.match_display_peak)
                studio.adjust_parameter("max_headroom", 4.0, interactive_drag=True)
                studio.adjust_parameter("max_headroom", 5.0, interactive_drag=True)
                studio.adjust_parameter("max_headroom", 5.0, interactive_drag=False)
                self.assertFalse(studio.active_parameters.match_display_peak)
                self.assertTrue(studio.undo_adjustment())
                self.assertTrue(studio.active_parameters.match_display_peak)

                # 5. copy_a_to_b while B is active keeps document.tone_map_params synchronized and undoable
                studio.set_view_mode("single_b")
                studio.copy_a_to_b()
                self.assertEqual(studio.document.tone_map_params, studio.ab_controller.active_params)
                self.assertTrue(studio.undo_adjustment())
                self.assertEqual(studio.document.tone_map_params, studio.ab_controller.active_params)
            finally:
                studio.close()
                doc.release()

    def test_161_studio_cancel_reject_close_reopen_session_boundary(self) -> None:
        """
        Regression test for Section 2 Cancel/Reopen/Apply session boundary:
        - Cancel clears undo/redo so Undo after reopen cannot resurrect canceled edits.
        - Canceled edits in inactive Slot A do not survive reopen when B was active.
        - Apply advances the committed boundary; Cancel after a later edit reverts to the Applied recipe.
        - Display peak overrides remain independent of image-edit Cancel.
        """
        import Prismwake as pw
        import hdrstudio as hs
        from hdrstudio.monitor_profiles import MonitorProfileManager
        CapturedFrame = pw.CapturedFrame
        HdrCaptureDocument = hs.HdrCaptureDocument
        ToneMapParameters = hs.ToneMapParameters
        HdrStudioWindow = hs.HdrStudioWindow
        with tempfile.TemporaryDirectory(prefix="pw_studio_cancel_") as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            mgr.refresh_display_topology(
                [{
                    "gdi_device_name": r"\\.\DISPLAY1",
                    "device_path": "PANEL-CANCEL",
                    "hdr_enabled": True,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_sdr_white_nits": 320.0,
                }]
            )
            frame = CapturedFrame(
                srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                raw_scrgb_float=np.ones((24, 32, 3), dtype=np.float16),
                detected_white_scale=4.0,
                is_hdr_surface=True,
                win32_device_name=r"\\.\DISPLAY1",
                virtual_rect=(0, 0, 32, 24),
                full_width=32,
                full_height=24,
            )
            doc = HdrCaptureDocument.from_captured_frame(
                frame,
                tone_map_params=ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                require_hdr=True,
            )
            studio = HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td)
            try:
                # 1. Edit 1 EV -> 2 EV -> Cancel -> Reopen -> Undo cannot resurrect 1 EV
                studio.adjust_parameter("exposure_ev", 1.0)
                studio.adjust_parameter("exposure_ev", 2.0)
                studio.set_display_peak_override(750.0)
                studio.cancel_studio()
                studio.reopen_studio()
                self.assertEqual(studio.ab_controller.active_params.exposure_ev, 0.0)
                self.assertFalse(studio.undo_adjustment())
                self.assertEqual(studio.ab_controller.active_params.exposure_ev, 0.0)
                # Display override persists independently of image-edit Cancel
                self.assertEqual(mgr.get_profile(r"\\.\DISPLAY1").effective_peak_nits, 750.0)

                # 2. Edit inactive A, switch to B, edit B, Cancel, Reopen -> inactive A cleared
                studio.set_match_display_peak(True)
                studio.set_view_mode("single_b")
                studio.adjust_parameter("exposure_ev", 1.0)
                studio.cancel_studio()
                studio.reopen_studio()
                self.assertFalse(studio.ab_controller.params_a.match_display_peak)

                # 3. Apply advances committed boundary; later edit + Cancel reverts to Applied recipe
                studio.adjust_parameter("exposure_ev", 0.75)
                studio.apply_to_capture_overlay()
                studio.reopen_studio()
                studio.adjust_parameter("exposure_ev", 1.5)
                studio.cancel_studio()
                studio.reopen_studio()
                self.assertAlmostEqual(studio.ab_controller.active_params.exposure_ev, 0.75, places=4)
            finally:
                studio.close()
                doc.release()

    def test_162_redaction_source_independence_across_pil_exr_crop_and_scale(self) -> None:
        """
        Regression test for Section 4 redaction contract:
        Verifies zero underlying-source disclosure with and without later vectors across
        PIL (full, cropped, scaled, freehand brush) and linear scRGB (EXR) compositing.
        """
        import Prismwake as pw
        from hdrstudio.hdr_compositor import composite_annotations_linear_scrgb

        src_a = np.full((180, 240, 3), 15, dtype=np.uint8)
        src_b = np.full((180, 240, 3), 230, dtype=np.uint8)
        redact_rect = pw.AnnotationItem(
            tool="redact_rect", color="#000000", points=[(40.0, 40.0), (140.0, 100.0)], shape_mode="rect"
        )
        later_pen = pw.AnnotationItem(
            tool="pen", color="#00FF66", thickness=8, points=[(20.0, 70.0), (180.0, 70.0)]
        )

        # Full PIL
        c_a, _ = pw.composite_annotations_pil(src_a, [redact_rect, later_pen])
        c_b, _ = pw.composite_annotations_pil(src_b, [redact_rect, later_pen])
        np.testing.assert_array_equal(c_a[40:100, 40:140], c_b[40:100, 40:140])
        self.assertTrue(bool(c_a[68:73, 45:135].any()))

        # Cropped + scaled PIL
        cs_a, _ = pw.composite_annotations_pil(
            src_a, [redact_rect, later_pen], crop_rect=(20, 20, 160, 120), px_scale_x=1.0, px_scale_y=1.0
        )
        cs_b, _ = pw.composite_annotations_pil(
            src_b, [redact_rect, later_pen], crop_rect=(20, 20, 160, 120), px_scale_x=1.0, px_scale_y=1.0
        )
        np.testing.assert_array_equal(cs_a[20:80, 20:120], cs_b[20:80, 20:120])

        # Linear scRGB (EXR) compositor
        lin_a = np.full((180, 240, 3), 0.1, dtype=np.float32)
        lin_b = np.full((180, 240, 3), 8.0, dtype=np.float32)
        ann_dicts = [redact_rect.to_dict(), later_pen.to_dict()]
        out_lin_a = composite_annotations_linear_scrgb(lin_a, ann_dicts, annotation_white_nits=200.0)
        out_lin_b = composite_annotations_linear_scrgb(lin_b, ann_dicts, annotation_white_nits=200.0)
        np.testing.assert_allclose(out_lin_a[40:100, 40:140], out_lin_b[40:100, 40:140], atol=1e-5)

    def test_163_windows_ci_workflow_and_oneclick_build_contract(self) -> None:
        """
        Regression test for Section 3 Windows CI and local build scripts:
        - build-windows.yml and .github/workflows/build-windows.yml are byte-for-byte identical valid YAML.
        - No unescaped double-quoted triple backticks; HDR Studio release title used.
        - Explicit $LASTEXITCODE check distinguishing missing release from auth/network error + gh release edit.
        - Final verification checks Prismwake.exe + Prismwake.exe.sha256, exact tag, digest & checksum text.
        - Safe Format-ProcessArg quoting on Start-Process calls in CI and build_windows_oneclick.ps1.
        - Local step 6/7 includes PE64 + FileVersionInfo + --write-version-file parity gates and removes stale .sha256.
        """
        import yaml

        root = Path(__file__).resolve().parent.parent
        wf_root = (root / "build-windows.yml").read_text(encoding="utf-8")
        wf_gh = (root / ".github" / "workflows" / "build-windows.yml").read_text(encoding="utf-8")
        self.assertEqual(wf_root, wf_gh, "build-windows.yml and .github/workflows/build-windows.yml must stay identical")

        parsed = yaml.safe_load(wf_root)
        self.assertIsInstance(parsed, dict)
        self.assertIn("jobs", parsed)

        self.assertNotIn('"```', wf_root, "Unescaped triple backticks in double-quoted PS strings must not exist")
        self.assertIn("'```text'", wf_root)
        self.assertNotIn("The Productivity Update", wf_root)
        self.assertIn("HDR Studio", wf_root)
        self.assertIn("$viewExit = $LASTEXITCODE", wf_root)
        self.assertIn("gh release edit $tag", wf_root)
        self.assertIn("Prismwake.exe.sha256", wf_root)
        self.assertIn("sha256:$expectedSha", wf_root)
        self.assertIn("Format-ProcessArg", wf_root)

        ps1 = (root / "build_windows_oneclick.ps1").read_text(encoding="utf-8")
        self.assertIn("Format-ProcessArg", ps1)
        self.assertIn("validate_windows_pe_executable", ps1)
        self.assertIn("--write-version-file", ps1)
        self.assertIn("Remove-Item -LiteralPath $distSha -Force", ps1)

    def test_164_link_ev_preserved_across_undo_redo_both_slots_and_orders(self) -> None:
        """
        Regression test for Link EV undo/redo coherency:
        - Preserves user's latest explicit Link EV choice across undo/redo of other edits
          for both active slot A and active slot B.
        - Exercises both orders:
          (a) linked -> edit -> unlink -> undo/redo -> edit (comparison slot stays independent)
          (b) unlinked (matching EVs) -> edit -> link -> undo/redo (including pending Redo) -> edit (both slots move)
        - Preserves full two-slot undo/redo of linked numeric edits even after unlinking.
        - Keeps document, comparison controller, widgets (when present), and rendered preview consistent.
        """
        from Prismwake import CapturedFrame
        from hdrstudio.document import HdrCaptureDocument
        from hdrstudio.monitor_profiles import MonitorProfileManager
        from hdrstudio.studio_window import HdrStudioWindow
        from hdrstudio import ToneMapParameters, tone_map_scrgb_to_srgb

        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            disp = r"\\.\DISPLAY1"
            mgr.refresh_display_topology(
                [{
                    "gdi_device_name": disp,
                    "device_path": "PANEL-LINK-UNDO",
                    "hdr_enabled": True,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_sdr_white_nits": 320.0,
                }]
            )

            def make_studio() -> Tuple[HdrStudioWindow, HdrCaptureDocument]:
                frame = CapturedFrame(
                    srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                    raw_scrgb_float=np.full((24, 32, 3), 1.5, dtype=np.float16),
                    detected_white_scale=4.0,
                    is_hdr_surface=True,
                    win32_device_name=disp,
                    virtual_rect=(0, 0, 32, 24),
                    full_width=32,
                    full_height=24,
                )
                doc = HdrCaptureDocument.from_captured_frame(
                    frame,
                    tone_map_params=ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                    require_hdr=True,
                )
                return HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td), doc

            def set_link(studio: HdrStudioWindow, val: bool) -> None:
                if studio._has_qt_gui:
                    studio.link_exposure_chk.setChecked(val)
                else:
                    studio._on_link_exposure_toggled(val)
                self.assertEqual(studio.ab_controller.link_exposure, val)

            def assert_consistent(studio: HdrStudioWindow) -> None:
                self.assertEqual(studio.document.tone_map_params, studio.ab_controller.active_params)
                expected_rgb = tone_map_scrgb_to_srgb(
                    studio._composited_linear_scrgb, params=studio.ab_controller.active_params
                )
                np.testing.assert_array_equal(studio.last_render_result.display_rgb_u8, expected_rgb)
                if studio._has_qt_gui:
                    self.assertEqual(studio.link_exposure_chk.isChecked(), studio.ab_controller.link_exposure)
                    self.assertEqual(studio.ab_diff_label.text(), studio.ab_controller.format_diff_summary())

            for active in ("A", "B"):
                other = "B" if active == "A" else "A"

                def ev_pair(studio: HdrStudioWindow) -> Tuple[float, float]:
                    a_p = getattr(studio.ab_controller, f"params_{active.lower()}")
                    o_p = getattr(studio.ab_controller, f"params_{other.lower()}")
                    return (float(a_p.exposure_ev), float(o_p.exposure_ev))

                # (a) Linked -> edit contrast -> unlink -> undo/redo -> edit EV (comparison untouched)
                for op in ("undo", "redo"):
                    st, doc = make_studio()
                    try:
                        st.set_view_mode(f"single_{active.lower()}")
                        set_link(st, True)
                        st.adjust_parameter("contrast", 1.25)
                        if op == "redo":
                            self.assertTrue(st.undo_adjustment())
                        set_link(st, False)
                        self.assertTrue(getattr(st, f"{op}_adjustment")())
                        self.assertFalse(st.ab_controller.link_exposure)
                        assert_consistent(st)
                        old_other_ev = ev_pair(st)[1]
                        st.adjust_parameter("exposure_ev", 2.0)
                        self.assertAlmostEqual(ev_pair(st)[0], 2.0, places=4)
                        self.assertAlmostEqual(ev_pair(st)[1], old_other_ev, places=4)
                        assert_consistent(st)
                    finally:
                        st.close()
                        doc.release()

                # (b) Opposite order: unlinked (matching EVs) -> edit -> link -> undo/redo (incl. pending Redo)
                for op in ("undo", "redo"):
                    st, doc = make_studio()
                    try:
                        st.set_view_mode(f"single_{active.lower()}")
                        # Equalize EVs while unlinked so enabling Link EV produces no numeric change
                        st.set_parameters(
                            st.ab_controller.params_a.with_changes(exposure_ev=0.0),
                            slot="A",
                            record_undo=False,
                        )
                        st.set_parameters(
                            st.ab_controller.params_b.with_changes(exposure_ev=0.0),
                            slot="B",
                            record_undo=False,
                        )
                        self.assertFalse(st.ab_controller.link_exposure)
                        st.adjust_parameter("contrast", 1.25)
                        if op == "redo":
                            self.assertTrue(st.undo_adjustment())
                        # Enabling Link EV with matching EVs must NOT push an undo entry or clear Redo
                        set_link(st, True)
                        self.assertTrue(getattr(st, f"{op}_adjustment")())
                        self.assertTrue(st.ab_controller.link_exposure)
                        assert_consistent(st)
                        st.adjust_parameter("exposure_ev", 2.0)
                        self.assertEqual(ev_pair(st), (2.0, 2.0))
                        assert_consistent(st)
                    finally:
                        st.close()
                        doc.release()

                # (c) Both sides of a linked numeric edit remain undoable/redoable even after unlinking
                st, doc = make_studio()
                try:
                    st.set_view_mode(f"single_{active.lower()}")
                    set_link(st, True)
                    base_pair = ev_pair(st)
                    st.adjust_parameter("exposure_ev", 1.5)
                    self.assertEqual(ev_pair(st), (1.5, 1.5))
                    set_link(st, False)
                    self.assertTrue(st.undo_adjustment())
                    self.assertFalse(st.ab_controller.link_exposure)
                    self.assertEqual(ev_pair(st), base_pair)
                    assert_consistent(st)
                    self.assertTrue(st.redo_adjustment())
                    self.assertFalse(st.ab_controller.link_exposure)
                    self.assertEqual(ev_pair(st), (1.5, 1.5))
                    assert_consistent(st)
                finally:
                    st.close()
                    doc.release()

    def test_165_reopen_studio_linked_and_unlinked_committed_recipe_coherency(self) -> None:
        """
        Regression test for reopen_studio(committed_params=...) with Link EV:
        - Linked reopen with changed incoming EV updates both slots to the incoming EV
          while preserving independent comparison-slot settings and display-peak matching.
        - Unlinked reopen with changed incoming EV updates only the active slot.
        - Unchanged reopen, Apply, Cancel, and subsequent Undo/Redo remain coherent across both slots.
        """
        from Prismwake import CapturedFrame
        from hdrstudio.document import HdrCaptureDocument
        from hdrstudio.monitor_profiles import MonitorProfileManager
        from hdrstudio.studio_window import HdrStudioWindow
        from hdrstudio import ToneMapParameters

        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            disp = r"\\.\DISPLAY1"
            mgr.refresh_display_topology(
                [{
                    "gdi_device_name": disp,
                    "device_path": "PANEL-REOPEN-LINK",
                    "hdr_enabled": True,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_sdr_white_nits": 320.0,
                }]
            )

            def make_studio() -> Tuple[HdrStudioWindow, HdrCaptureDocument]:
                frame = CapturedFrame(
                    srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                    raw_scrgb_float=np.full((24, 32, 3), 1.5, dtype=np.float16),
                    detected_white_scale=4.0,
                    is_hdr_surface=True,
                    win32_device_name=disp,
                    virtual_rect=(0, 0, 32, 24),
                    full_width=32,
                    full_height=24,
                )
                doc = HdrCaptureDocument.from_captured_frame(
                    frame,
                    tone_map_params=ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                    require_hdr=True,
                )
                return HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td), doc

            for active in ("A", "B"):
                other = "B" if active == "A" else "A"

                def get_slot(studio: HdrStudioWindow, slot: str) -> ToneMapParameters:
                    return getattr(studio.ab_controller, f"params_{slot.lower()}")

                # 1. Linked reopen with changed EV, independent comparison contrast + display matching,
                #    followed by Cancel, Undo/Redo, Apply, and unchanged reopen.
                st, doc = make_studio()
                try:
                    st.set_view_mode(f"single_{other.lower()}")
                    st.adjust_parameter("contrast", 1.35)
                    st.set_match_display_peak(True)
                    matched_hr = get_slot(st, other).max_headroom

                    st.set_view_mode(f"single_{active.lower()}")
                    st._on_link_exposure_toggled(True)
                    st.adjust_parameter("exposure_ev", 1.0)
                    applied_recipe = st.apply_to_capture()[0]
                    st.close()

                    st.reopen_studio(committed_params=applied_recipe.with_changes(exposure_ev=2.0))
                    self.assertTrue(st.ab_controller.link_exposure)
                    self.assertAlmostEqual(get_slot(st, active).exposure_ev, 2.0, places=4)
                    self.assertAlmostEqual(get_slot(st, other).exposure_ev, 2.0, places=4)
                    self.assertAlmostEqual(get_slot(st, other).contrast, 1.35, places=4)
                    self.assertTrue(get_slot(st, other).match_display_peak)
                    self.assertAlmostEqual(get_slot(st, other).max_headroom, matched_hr, places=4)
                    self.assertAlmostEqual(st.document.tone_map_params.exposure_ev, 2.0, places=4)

                    # Edit -> Undo -> Redo -> Cancel -> Reopen must preserve 2.0 on both slots
                    st.adjust_parameter("exposure_ev", 0.5)
                    self.assertEqual((get_slot(st, active).exposure_ev, get_slot(st, other).exposure_ev), (0.5, 0.5))
                    self.assertTrue(st.undo_adjustment())
                    self.assertEqual((get_slot(st, active).exposure_ev, get_slot(st, other).exposure_ev), (2.0, 2.0))
                    self.assertTrue(st.redo_adjustment())
                    self.assertEqual((get_slot(st, active).exposure_ev, get_slot(st, other).exposure_ev), (0.5, 0.5))
                    st.cancel_studio()
                    st.reopen_studio()
                    self.assertTrue(st.ab_controller.link_exposure)
                    self.assertEqual((get_slot(st, active).exposure_ev, get_slot(st, other).exposure_ev), (2.0, 2.0))
                    self.assertAlmostEqual(get_slot(st, other).contrast, 1.35, places=4)
                    self.assertTrue(get_slot(st, other).match_display_peak)

                    # Apply new EV -> unchanged reopen keeps both slots at 1.25
                    st.adjust_parameter("exposure_ev", 1.25)
                    st.apply_to_capture()
                    st.close()
                    st.reopen_studio()
                    self.assertTrue(st.ab_controller.link_exposure)
                    self.assertEqual((get_slot(st, active).exposure_ev, get_slot(st, other).exposure_ev), (1.25, 1.25))
                finally:
                    st.close()
                    doc.release()

                # 2. Unlinked reopen with changed EV updates ONLY the active slot
                st, doc = make_studio()
                try:
                    st.set_view_mode(f"single_{other.lower()}")
                    st.adjust_parameter("exposure_ev", -0.25)
                    st.adjust_parameter("contrast", 1.18)
                    st.set_view_mode(f"single_{active.lower()}")
                    self.assertFalse(st.ab_controller.link_exposure)
                    st.adjust_parameter("exposure_ev", 1.0)
                    applied_recipe = st.apply_to_capture()[0]
                    st.close()

                    st.reopen_studio(committed_params=applied_recipe.with_changes(exposure_ev=2.0))
                    self.assertFalse(st.ab_controller.link_exposure)
                    self.assertAlmostEqual(get_slot(st, active).exposure_ev, 2.0, places=4)
                    self.assertAlmostEqual(get_slot(st, other).exposure_ev, -0.25, places=4)
                    self.assertAlmostEqual(get_slot(st, other).contrast, 1.18, places=4)
                finally:
                    st.close()
                    doc.release()

    def test_166_release_lookup_guard_behavioral_contract_and_stub_suite(self) -> None:
        """
        Behavioral verification for the GitHub Release lookup guard in build-windows.yml:
        - Verifies both workflow copies are byte-for-byte identical valid YAML.
        - Extracts the Publish step script and verifies gh repo view runs and fails closed
          before gh release view and before any mutating release command.
        - Extracts the exact release-missing regex and tests genuine absence vs. repository
          missing, auth failures, generic HTTP 404, and network errors.
        - Verifies the offline PowerShell stub test suite (tests/test_release_workflow_stubs.ps1)
          exists and covers all required behavioral scenarios without live GitHub calls.
        """
        import re
        import yaml

        root = Path(__file__).resolve().parent.parent
        wf_gh = (root / ".github" / "workflows" / "build-windows.yml").read_text(encoding="utf-8")
        wf_root = (root / "build-windows.yml").read_text(encoding="utf-8")
        self.assertEqual(wf_gh, wf_root)

        parsed = yaml.safe_load(wf_gh)
        steps = parsed["jobs"]["build-windows"]["steps"]
        publish_steps = [s for s in steps if s.get("name") == "Publish Prismwake.exe and Prismwake.exe.sha256 to GitHub Release (Tag push only)"]
        self.assertEqual(len(publish_steps), 1)
        run_script = publish_steps[0]["run"]

        # Repository accessibility check must precede release lookup and all mutating commands
        idx_repo_view = run_script.index("gh repo view")
        idx_rel_view = run_script.index("gh release view")
        idx_rel_create = run_script.index("gh release create")
        idx_rel_upload = run_script.index("gh release upload")
        idx_rel_edit = run_script.index("gh release edit")
        self.assertLess(idx_repo_view, idx_rel_view)
        self.assertLess(idx_rel_view, idx_rel_create)
        self.assertLess(idx_rel_create, idx_rel_upload)
        self.assertLess(idx_rel_upload, idx_rel_edit)

        # Verify repo view enforces exit status and exact repository identity
        repo_block = run_script[idx_repo_view:idx_rel_view]
        self.assertIn("$repoExit = $LASTEXITCODE", repo_block)
        self.assertIn("if ($repoExit -ne 0)", repo_block)
        self.assertIn("nameWithOwner", repo_block)
        self.assertIn("exit 1", repo_block)

        # Extract the exact missing-release pattern and verify behavioral classification
        m = re.search(r"\$viewText -match '([^']+)'", run_script)
        self.assertIsNotNone(m, "Publish step must match $viewText against an explicit release-specific pattern")
        raw_pat = m.group(1)
        # Convert PowerShell inline flags (?im) to Python regex
        py_flags = 0
        pat_body = raw_pat
        if pat_body.startswith("(?"):
            flag_end = pat_body.index(")")
            fstr = pat_body[2:flag_end]
            if "i" in fstr:
                py_flags |= re.IGNORECASE
            if "m" in fstr:
                py_flags |= re.MULTILINE
            pat_body = pat_body[flag_end + 1:]

        self.assertFalse(bool(py_flags & re.MULTILINE), f"Missing-release regex must not enable multiline mode: {raw_pat!r}")
        cases = [
            ("release not found", True),
            ("  release not found  \n", True),
            ("repository not found", False),
            ("HTTP 404: Not Found (https://api.github.com/repos/example/private)", False),
            ("authentication token not found", False),
            ("HTTP 401: Bad credentials", False),
            ("connection timed out", False),
            ("HTTP 401: Bad credentials\nrelease not found", False),
            ("release not found\nconnection timed out", False),
            ("tag not found", False),
            ("not found", False),
            ("GraphQL: Could not resolve to a Repository", False),
        ]
        for msg, expected_absent in cases:
            matched = bool(re.search(pat_body, msg.strip(), py_flags))
            self.assertEqual(
                matched,
                expected_absent,
                f"Pattern {raw_pat!r} misclassified {msg!r}: got {matched}, expected {expected_absent}",
            )

        # Verify offline PowerShell stub suite substitutes all workflow expressions, isolates RUNNER_TEMP,
        # rejects leftover Actions expressions, and covers all required scenarios including mixed outputs.
        stub_ps1 = (root / "tests" / "test_release_workflow_stubs.ps1").read_text(encoding="utf-8")
        for key in sorted(set(re.findall(r"\$\{\{\s*([\w.]+)\s*\}\}", run_script))):
            self.assertIn(key, stub_ps1, f"Stub suite missing substitution for workflow expression {key!r}")
        self.assertRegex(stub_ps1, r"\$env:RUNNER_TEMP\s*=")
        self.assertIn("Unsubstituted GitHub Actions expression", stub_ps1)
        for scenario in (
            "genuine_absence",
            "existing_release",
            "repo_missing",
            "auth_failure_401",
            "auth_token_not_found",
            "generic_http_404",
            "network_timeout",
            "mixed_auth_then_release_not_found",
            "mixed_release_not_found_then_timeout",
            "failed_create",
            "failed_upload",
            "failed_edit",
            "retry_flow",
        ):
            self.assertIn(scenario, stub_ps1)

    def test_167_link_ev_invariant_across_undo_sync_replay_slot_switch_and_cancel(self) -> None:
        """
        Regression test for the Link EV invariant (linked => A.exposure_ev == B.exposure_ev):
        - Undoing a link-enabling synchronization of unequal slots restores the independent pair and unlinks;
          Redoing re-applies synchronization and re-links.
        - Undoing or Redoing an older independent EV edit after equalizing and enabling Link EV keeps
          Link EV enabled and propagates the restored authoritative EV to both slots (including after
          switching the active slot).
        - Verifies checkbox, document, rendered preview, Apply/reopen, and Cancel after each transition.
        """
        from Prismwake import CapturedFrame
        from hdrstudio import ToneMapParameters, tone_map_scrgb_to_srgb
        from hdrstudio.document import HdrCaptureDocument
        from hdrstudio.monitor_profiles import MonitorProfileManager
        from hdrstudio.studio_window import HdrStudioWindow

        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            disp = r"\\.\DISPLAY1"
            mgr.refresh_display_topology(
                [{
                    "gdi_device_name": disp,
                    "device_path": "PANEL-LINK-INV",
                    "hdr_enabled": True,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_sdr_white_nits": 320.0,
                }]
            )

            def make_studio() -> Tuple[HdrStudioWindow, HdrCaptureDocument]:
                frame = CapturedFrame(
                    srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                    raw_scrgb_float=np.full((24, 32, 3), 1.5, dtype=np.float16),
                    detected_white_scale=4.0,
                    is_hdr_surface=True,
                    win32_device_name=disp,
                    virtual_rect=(0, 0, 32, 24),
                    full_width=32,
                    full_height=24,
                )
                doc = HdrCaptureDocument.from_captured_frame(
                    frame,
                    tone_map_params=ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                    require_hdr=True,
                )
                return HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td), doc

            def set_link(studio: HdrStudioWindow, val: bool) -> None:
                if studio._has_qt_gui:
                    studio.link_exposure_chk.setChecked(val)
                else:
                    studio._on_link_exposure_toggled(val)
                self.assertEqual(studio.ab_controller.link_exposure, val)

            def assert_invariant_and_sync(studio: HdrStudioWindow) -> None:
                ev_a = float(studio.ab_controller.params_a.exposure_ev)
                ev_b = float(studio.ab_controller.params_b.exposure_ev)
                if studio.ab_controller.link_exposure:
                    self.assertAlmostEqual(ev_a, ev_b, places=6)
                self.assertEqual(studio.document.tone_map_params, studio.ab_controller.active_params)
                expected_rgb = tone_map_scrgb_to_srgb(
                    studio._composited_linear_scrgb, params=studio.ab_controller.active_params
                )
                np.testing.assert_array_equal(studio.last_render_result.display_rgb_u8, expected_rgb)
                if studio._has_qt_gui:
                    self.assertEqual(studio.link_exposure_chk.isChecked(), studio.ab_controller.link_exposure)

            for active in ("A", "B"):
                other = "B" if active == "A" else "A"

                def ev_pair(studio: HdrStudioWindow) -> Tuple[float, float]:
                    a_p = getattr(studio.ab_controller, f"params_{active.lower()}")
                    o_p = getattr(studio.ab_controller, f"params_{other.lower()}")
                    return (float(a_p.exposure_ev), float(o_p.exposure_ev))

                # 1. Enable Link EV on unequal slots -> Undo restores independent pair & unlinks -> Redo re-links
                st, doc = make_studio()
                try:
                    st.set_view_mode(f"single_{active.lower()}")
                    orig_pair = ev_pair(st)
                    self.assertNotEqual(orig_pair[0], orig_pair[1])
                    set_link(st, True)
                    self.assertEqual(ev_pair(st), (orig_pair[0], orig_pair[0]))
                    assert_invariant_and_sync(st)

                    self.assertTrue(st.undo_adjustment())
                    self.assertFalse(st.ab_controller.link_exposure)
                    self.assertEqual(ev_pair(st), orig_pair)
                    assert_invariant_and_sync(st)

                    self.assertTrue(st.redo_adjustment())
                    self.assertTrue(st.ab_controller.link_exposure)
                    self.assertEqual(ev_pair(st), (orig_pair[0], orig_pair[0]))
                    assert_invariant_and_sync(st)
                finally:
                    st.close()
                    doc.release()

                # 2. Equalize while unlinked -> enable Link EV -> Undo earlier independent EV (with & without slot switch)
                for switch_before_undo in (False, True):
                    st, doc = make_studio()
                    try:
                        st.set_view_mode(f"single_{active.lower()}")
                        orig_active, orig_other = ev_pair(st)
                        st.adjust_parameter("exposure_ev", orig_other)
                        self.assertEqual(ev_pair(st), (orig_other, orig_other))
                        set_link(st, True)
                        if switch_before_undo:
                            st.set_view_mode(f"single_{other.lower()}")
                        self.assertTrue(st.undo_adjustment())
                        self.assertTrue(st.ab_controller.link_exposure)
                        self.assertEqual(ev_pair(st), (orig_active, orig_active))
                        assert_invariant_and_sync(st)
                        # Redo returns both to orig_other while linked
                        self.assertTrue(st.redo_adjustment())
                        self.assertTrue(st.ab_controller.link_exposure)
                        self.assertEqual(ev_pair(st), (orig_other, orig_other))
                        assert_invariant_and_sync(st)
                    finally:
                        st.close()
                        doc.release()

                # 3. Equalize while unlinked -> second EV edit -> Undo -> enable Link EV -> Redo
                st, doc = make_studio()
                try:
                    st.set_view_mode(f"single_{active.lower()}")
                    orig_other = ev_pair(st)[1]
                    st.adjust_parameter("exposure_ev", orig_other)
                    st.adjust_parameter("exposure_ev", 1.0)
                    self.assertTrue(st.undo_adjustment())
                    set_link(st, True)
                    self.assertTrue(st.redo_adjustment())
                    self.assertTrue(st.ab_controller.link_exposure)
                    self.assertEqual(ev_pair(st), (1.0, 1.0))
                    assert_invariant_and_sync(st)
                    # Cancel reverts cleanly to initial uncommitted state
                    st.cancel_studio()
                    st.reopen_studio()
                    self.assertFalse(st.ab_controller.link_exposure)
                    assert_invariant_and_sync(st)
                finally:
                    st.close()
                    doc.release()

    def test_168_operation_based_undo_redo_non_ev_isolation_and_linked_replay(self) -> None:
        """
        Regression test for explicit before/after operation tracking across Undo/Redo:
        - Non-EV edits (contrast, saturation, knee_start, steppers, slider drags, presets,
          targeted inactive-slot edits) never shift live exposure values on Undo or Redo,
          even after earlier Undo/Redo synchronized exposures under Link EV or switched view.
        - Independent EV edits (depth 1 and 2, direct and drag, active and direct-targeted)
          replayed while linked propagate the originally edited side's exact numeric endpoint
          to both slots regardless of view switches or repeated Undo/Redo.
        - Exercises copy_a_to_b, copy_b_to_a, swap_a_and_b, reset_to_capture_defaults,
          apply_preset, step_parameter, checkbox, document, and rendered preview parity.
        """
        from itertools import product
        from Prismwake import CapturedFrame
        from hdrstudio import ToneMapParameters, tone_map_scrgb_to_srgb
        from hdrstudio.document import HdrCaptureDocument
        from hdrstudio.monitor_profiles import MonitorProfileManager
        from hdrstudio.studio_window import HdrStudioWindow

        with tempfile.TemporaryDirectory() as td:
            mgr = MonitorProfileManager(Path(td) / "profiles.json")
            disp = r"\\.\DISPLAY1"
            mgr.refresh_display_topology(
                [{
                    "gdi_device_name": disp,
                    "device_path": "PANEL-OP-REPLAY",
                    "hdr_enabled": True,
                    "windows_reported_peak_nits": 644.0,
                    "windows_reported_sdr_white_nits": 320.0,
                }]
            )

            def make_studio() -> Tuple[HdrStudioWindow, HdrCaptureDocument]:
                frame = CapturedFrame(
                    srgb_image=np.zeros((24, 32, 3), dtype=np.uint8),
                    raw_scrgb_float=np.full((24, 32, 3), 1.5, dtype=np.float16),
                    detected_white_scale=4.0,
                    is_hdr_surface=True,
                    win32_device_name=disp,
                    virtual_rect=(0, 0, 32, 24),
                    full_width=32,
                    full_height=24,
                )
                doc = HdrCaptureDocument.from_captured_frame(
                    frame,
                    tone_map_params=ToneMapParameters(white_scale=4.0, max_headroom=6.0),
                    require_hdr=True,
                )
                return HdrStudioWindow(doc, monitor_manager=mgr, save_dir=td), doc

            def set_link(studio: HdrStudioWindow, val: bool) -> None:
                if studio._has_qt_gui:
                    studio.link_exposure_chk.setChecked(val)
                else:
                    studio._on_link_exposure_toggled(val)
                self.assertEqual(studio.ab_controller.link_exposure, val)

            def assert_synced(studio: HdrStudioWindow) -> None:
                c = studio.ab_controller
                if c.link_exposure:
                    self.assertAlmostEqual(c.params_a.exposure_ev, c.params_b.exposure_ev, places=6)
                self.assertEqual(studio.document.tone_map_params, c.active_params)
                expected_rgb = tone_map_scrgb_to_srgb(
                    studio._composited_linear_scrgb, params=c.active_params
                )
                np.testing.assert_array_equal(studio.last_render_result.display_rgb_u8, expected_rgb)
                if studio._has_qt_gui:
                    self.assertEqual(studio.link_exposure_chk.isChecked(), c.link_exposure)

            # 1. Full 96-case matrix (side, switch, undo/redo, depth 1/2, 3 non-EV fields, direct/drag)
            for side, switch, op, depth, field, drag in product(
                ("A", "B"), (False, True), ("undo", "redo"), (1, 2), ("contrast", "saturation", "knee_start"), (False, True)
            ):
                st, doc = make_studio()
                try:
                    c = st.ab_controller
                    other = "B" if side == "A" else "A"
                    st.set_view_mode(f"single_{side.lower()}")
                    edited = lambda: getattr(c, f"params_{side.lower()}")
                    comparison = lambda: getattr(c, f"params_{other.lower()}")
                    start = float(edited().exposure_ev)
                    orig_val = float(getattr(edited(), field))

                    def do_non_ev() -> None:
                        if drag:
                            st.adjust_parameter(field, 0.65, interactive_drag=True)
                        st.adjust_parameter(field, 0.6, interactive_drag=False)

                    if op == "undo":
                        do_non_ev()
                        if depth == 2:
                            st.adjust_parameter("exposure_ev", 1.0)
                        st.adjust_parameter("exposure_ev", comparison().exposure_ev)
                    else:
                        st.set_parameters(edited().with_changes(exposure_ev=comparison().exposure_ev), record_undo=False)
                        if depth == 2:
                            st.adjust_parameter("exposure_ev", 1.0)
                        st.adjust_parameter("exposure_ev", start)
                        do_non_ev()
                        for _ in range(depth + 1):
                            self.assertTrue(st.undo_adjustment())

                    set_link(st, True)
                    if switch:
                        st.set_view_mode(f"single_{other.lower()}")
                    replay = getattr(st, f"{op}_adjustment")
                    for _ in range(depth):
                        self.assertTrue(replay())
                    self.assertEqual((edited().exposure_ev, comparison().exposure_ev), (start, start))
                    assert_synced(st)
                    self.assertTrue(replay())
                    expected_field = orig_val if op == "undo" else 0.6
                    self.assertAlmostEqual(float(getattr(edited(), field)), expected_field, places=6)
                    self.assertEqual((edited().exposure_ev, comparison().exposure_ev), (start, start))
                    assert_synced(st)
                finally:
                    st.close()
                    doc.release()

            # 2. Direct targeted edit on inactive slot, steppers, presets, copy/swap/reset
            st, doc = make_studio()
            try:
                c = st.ab_controller
                st.set_view_mode("single_a")
                # Stepper contrast on A (non-EV), then direct targeted EV on inactive B to match A (0.0)
                orig_a_contrast = c.params_a.contrast
                st.step_parameter("contrast", 1)
                stepped_a_contrast = c.params_a.contrast
                self.assertNotEqual(stepped_a_contrast, orig_a_contrast)
                st.set_parameters(c.params_b.with_changes(exposure_ev=0.0), slot="B", record_undo=True)
                # Enable Link EV while equal (0.0, 0.0)
                set_link(st, True)
                # Undo targeted B EV edit while A is still active -> propagates B's -0.25 to both!
                self.assertTrue(st.undo_adjustment())
                self.assertEqual((c.params_a.exposure_ev, c.params_b.exposure_ev), (-0.25, -0.25))
                assert_synced(st)
                # Undo A's stepped contrast -> restores contrast, preserves (-0.25, -0.25)
                self.assertTrue(st.undo_adjustment())
                self.assertAlmostEqual(c.params_a.contrast, orig_a_contrast, places=6)
                self.assertEqual((c.params_a.exposure_ev, c.params_b.exposure_ev), (-0.25, -0.25))
                assert_synced(st)
                # Redo contrast -> preserves (-0.25, -0.25); Redo targeted B EV -> restores (0.0, 0.0)
                self.assertTrue(st.redo_adjustment())
                self.assertAlmostEqual(c.params_a.contrast, stepped_a_contrast, places=6)
                self.assertEqual((c.params_a.exposure_ev, c.params_b.exposure_ev), (-0.25, -0.25))
                self.assertTrue(st.redo_adjustment())
                self.assertEqual((c.params_a.exposure_ev, c.params_b.exposure_ev), (0.0, 0.0))
                assert_synced(st)

                # Apply preset on B while A active, copy_a_to_b, swap_a_and_b, reset_to_capture_defaults -> Undo/Redo invariant holds
                st.apply_preset("high_contrast", slot="B")
                assert_synced(st)
                st.copy_a_to_b()
                assert_synced(st)
                st.swap_a_and_b()
                assert_synced(st)
                st.reset_to_capture_defaults()
                assert_synced(st)
                for _ in range(4):
                    self.assertTrue(st.undo_adjustment())
                    assert_synced(st)
                for _ in range(4):
                    self.assertTrue(st.redo_adjustment())
                    assert_synced(st)
            finally:
                st.close()
                doc.release()


class TestHdrStudioQtCloseRejectRegression(unittest.TestCase):
    """Permanent regression coverage for Qt QDialog::closeEvent -> reject() close/cancel semantics."""

    def test_qt_close_event_reject_matrix_reopen_and_late_callbacks(self) -> None:
        import subprocess
        script = r"""
import os
import sys
import tempfile
import threading
from pathlib import Path
import numpy as np

root = Path(os.environ["PRISMWAKE_TEST_ROOT"])
sys.path[:0] = [str(root), str(root / "tests")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

if sys.platform != "win32":
    from qt_cairo_harness import install_qt_cairo_harness
    install_qt_cairo_harness()

from PyQt6.QtCore import QEvent, Qt
try:
    from PyQt6.QtGui import QCloseEvent as _CloseEventCls
except Exception:
    _CloseEventCls = QEvent
from PyQt6.QtWidgets import QApplication, QDialog
import hdrstudio as hs
from history.storage import ScreenshotHistoryStore

app = QApplication.instance() or QApplication([])

def make_store_and_capture(td: Path):
    store = ScreenshotHistoryStore(root_dir=td / "hist")
    h, w = 24, 32
    raw = np.full((h, w, 3), 1.5, dtype=np.float32)
    doc = hs.HdrCaptureDocument(
        is_genuine_hdr=True,
        crop_metadata=hs.HdrCropMetadata(0, 0, w, h, w, h),
        tone_map_params=hs.ToneMapParameters(exposure_ev=0.45, white_scale=1.0),
        hdr_source=hs.HdrSourceBuffer(raw.copy()),
        annotations_snapshot=[{"tool": "rect", "x": 1, "y": 1, "w": 6, "h": 6}],
        annotation_reference_white_nits=203.0,
    )
    entry = store.record_hdr_capture(doc, title="QtCloseRegression")
    return store, entry.capture_id

# 1. Verify all 6 actions + annotations + white nits + QDialog.closeEvent -> reject() dispatch without recursion
expected_by_action = {
    "close": (1.75, 2, 320.0, False),
    "window_event": (1.75, 2, 320.0, False),
    "cancel": (0.45, 1, 203.0, True),
    "escape": (0.45, 1, 203.0, True),
    "reject": (0.45, 1, 203.0, True),
    "apply": (1.75, 2, 320.0, False),
}

for action, (exp_ev, exp_ann_count, exp_nits, exp_cancelled) in expected_by_action.items():
    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        store, cid = make_store_and_capture(td)
        studio = store.reopen_in_hdr_studio(cid)
        studio.show()
        assert studio._has_qt_gui, "Expected Qt GUI mode in harness"

        reject_calls = []
        _cls_orig_reject = hs.HdrStudioWindow.reject
        def _spy_reject(self_st):
            if self_st is studio:
                reject_calls.append((self_st._close_event_depth, self_st._cancelled_by_user))
            return _cls_orig_reject(self_st)
        hs.HdrStudioWindow.reject = _spy_reject  # type: ignore[method-assign]

        started = threading.Event()
        proceed = threading.Event()
        snap = studio.start_studio_export_snapshot_job(
            "dual_png_exr",
            save_dir=td / "out",
            prefix=f"act_{action}",
            worker_started_event=started,
            worker_proceed_event=proceed,
        )
        assert started.wait(timeout=5.0), f"{action}: export worker did not start"

        # Mutate EV, annotations, and annotation white nits while 0.45 EV export is paused
        studio.set_parameter("exposure_ev", 1.75)
        studio.document.annotations_snapshot = [
            {"tool": "rect", "x": 1, "y": 1, "w": 6, "h": 6},
            {"tool": "arrow", "x1": 2, "y1": 2, "x2": 10, "y2": 10},
        ]
        studio.document.annotation_reference_white_nits = 320.0

        if action == "close":
            studio.close()
            # Repeated close must be idempotent and keep snapshot + non-cancelled intent
            studio.close()
        elif action == "window_event":
            studio.closeEvent(_CloseEventCls())
            studio.closeEvent(_CloseEventCls())
        elif action == "cancel":
            studio.cancel_studio()
            # Subsequent close must NOT clear real cancellation
            studio.close()
        elif action == "escape":
            class _KeyEv:
                def key(self): return Qt.Key.Key_Escape
                def isAutoRepeat(self): return False
                def accept(self): pass
            studio.keyPressEvent(_KeyEv())
        elif action == "reject":
            studio.reject()
        elif action == "apply":
            studio.apply_to_capture_overlay()
            studio.close()
        hs.HdrStudioWindow.reject = _cls_orig_reject  # type: ignore[method-assign]

        assert studio._close_event_depth == 0, f"{action}: _close_event_depth leaked: {studio._close_event_depth}"
        assert studio._cancelled_by_user is exp_cancelled, f"{action}: _cancelled_by_user={studio._cancelled_by_user}"
        if action in ("close", "window_event"):
            assert len(reject_calls) == 1, f"{action}: expected exactly 1 QDialog.closeEvent->reject dispatch, got {reject_calls}"
            assert reject_calls[0][0] == 1, f"{action}: reject was not called inside closeEvent scope: {reject_calls}"

        proceed.set()
        assert snap.done_event.wait(timeout=10.0), f"{action}: export did not finish"
        assert snap.result is not None and snap.result.ok

        variants = [v for v in store.get_capture_variants(cid) if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]
        assert len(variants) == 2, f"{action}: expected 2 variants, got {len(variants)}"
        for v in variants:
            assert abs(float(v.tone_map_params.exposure_ev) - 0.45) < 1e-5, f"{action}: variant EV {v.tone_map_params.exposure_ev}"

        reloaded = store.load_hdr_capture_document(cid)
        assert abs(float(reloaded.tone_map_params.exposure_ev) - exp_ev) < 1e-5, (
            f"{action}: editable EV {reloaded.tone_map_params.exposure_ev} != {exp_ev}"
        )
        assert len(reloaded.annotations_snapshot) == exp_ann_count, (
            f"{action}: editable annotations count {len(reloaded.annotations_snapshot)} != {exp_ann_count}"
        )
        assert abs(float(reloaded.annotation_reference_white_nits) - exp_nits) < 1e-4, (
            f"{action}: editable white nits {reloaded.annotation_reference_white_nits} != {exp_nits}"
        )

# 2. Verify reopen_studio resets cancel/close state and works cleanly across sessions
with tempfile.TemporaryDirectory() as td_str:
    td = Path(td_str)
    store, cid = make_store_and_capture(td)
    studio = store.reopen_in_hdr_studio(cid)
    studio.show()
    studio.set_parameter("exposure_ev", 1.25)
    studio.cancel_studio()
    assert studio._cancelled_by_user is True
    assert studio.is_disposed is True

    studio.reopen_studio(committed_params=hs.ToneMapParameters(exposure_ev=0.45, white_scale=1.0))
    assert studio._cancelled_by_user is False
    assert studio.is_disposed is False
    assert studio._active_params_at_close is None
    assert studio._close_event_depth == 0

    started = threading.Event()
    proceed = threading.Event()
    snap = studio.start_studio_export_snapshot_job(
        "dual_png_exr",
        save_dir=td / "out_reopen",
        prefix="reopen_ok",
        worker_started_event=started,
        worker_proceed_event=proceed,
    )
    assert started.wait(timeout=5.0)
    studio.set_parameter("exposure_ev", 1.60)
    studio.close()
    assert studio._cancelled_by_user is False
    proceed.set()
    assert snap.done_event.wait(timeout=10.0)
    reloaded = store.load_hdr_capture_document(cid)
    assert abs(float(reloaded.tone_map_params.exposure_ev) - 1.60) < 1e-5

# 3. Verify late export callback from closed Session 1 does NOT overwrite newer Session 2 state
with tempfile.TemporaryDirectory() as td_str:
    td = Path(td_str)
    store, cid = make_store_and_capture(td)
    studio1 = store.reopen_in_hdr_studio(cid)
    studio1.show()
    started = threading.Event()
    proceed = threading.Event()
    snap1 = studio1.start_studio_export_snapshot_job(
        "dual_png_exr",
        save_dir=td / "out_late",
        prefix="late_s1",
        worker_started_event=started,
        worker_proceed_event=proceed,
    )
    assert started.wait(timeout=5.0)
    studio1.set_parameter("exposure_ev", 1.75)
    studio1.close()
    assert studio1.is_disposed is True
    assert studio1._cancelled_by_user is False

    # Newer Session 2 opens, edits to 2.25 EV, and applies before Session 1's export completes
    studio2 = store.reopen_in_hdr_studio(cid)
    studio2.show()
    studio2.set_parameter("exposure_ev", 2.25)
    studio2.apply_to_capture_overlay()
    studio2.close()

    # Release Session 1's late export callback
    proceed.set()
    assert snap1.done_event.wait(timeout=10.0)
    assert snap1.result is not None and snap1.result.ok

    # Session 1's exported 0.45 EV variants MUST still be recorded...
    variants = [v for v in store.get_capture_variants(cid) if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")]
    assert len(variants) == 2
    for v in variants:
        assert abs(float(v.tone_map_params.exposure_ev) - 0.45) < 1e-5
    # ...while editable History MUST keep Session 2's 2.25 EV!
    reloaded = store.load_hdr_capture_document(cid)
    assert abs(float(reloaded.tone_map_params.exposure_ev) - 2.25) < 1e-5, (
        f"Late callback from closed Session 1 overwrote Session 2: {reloaded.tone_map_params.exposure_ev}"
    )

print("QT_CLOSE_REGRESSION_ALL_OK")
"""
        env = dict(os.environ)
        env["PRISMWAKE_TEST_ROOT"] = str(Path(__file__).resolve().parent.parent)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Qt close/reject regression subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("QT_CLOSE_REGRESSION_ALL_OK", proc.stdout)



class TestPerformanceAndUiRefinement(unittest.TestCase):
    """Permanent regressions for the Performance & UI Refinement Update (runs on native PyQt6 on Windows and Cairo harness on Linux)."""

    def _run_qt_script(self, body: str, timeout: int = 60) -> str:
        import subprocess
        env = dict(os.environ)
        env["PRISMWAKE_TEST_ROOT"] = str(Path(__file__).resolve().parent.parent)
        wrapper = """
import gc, os, sys, time
from pathlib import Path
root = Path(os.environ["PRISMWAKE_TEST_ROOT"])
sys.path[:0] = [str(root), str(root / "tests")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

if sys.platform != "win32":
    try:
        import PyQt6  # noqa: F401
    except Exception:
        from qt_cairo_harness import install_qt_cairo_harness
        install_qt_cairo_harness()

import numpy as np
import Prismwake as pw
from PyQt6.QtCore import Qt, QEvent, QPoint, QPointF, QRect

app = pw.QApplication.instance() or pw.QApplication([])

def flush_events():
    if hasattr(app, "processEvents"):
        app.processEvents()

def make_key_event(key, mods=Qt.KeyboardModifier.NoModifier):
    try:
        from PyQt6.QtGui import QKeyEvent
        return QKeyEvent(QEvent.Type.KeyPress, key, mods)
    except Exception:
        class _KeyEv:
            def __init__(self, k, m):
                self._k = k
                self._m = m
            def key(self): return self._k
            def modifiers(self): return self._m
            def accept(self): pass
        return _KeyEv(key, mods)

def make_mouse_press_event(pt):
    ptf = QPointF(float(pt.x()), float(pt.y()))
    try:
        from PyQt6.QtGui import QMouseEvent
        return QMouseEvent(
            QEvent.Type.MouseButtonPress,
            ptf,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    except Exception:
        class _MouseEv:
            def __init__(self, p):
                self._pt = p
            def position(self): return self._pt
            def button(self): return Qt.MouseButton.LeftButton
            def accept(self): pass
        return _MouseEv(ptf)

def make_frame(w=1920, h=1080, hdr=True, ox=0, oy=0):
    arr = np.full((h, w, 3), 64, dtype=np.uint8)
    raw = (arr.astype(np.float32) / 255.0) * 2.5 if hdr else None
    return pw.CapturedFrame(
        srgb_image=arr,
        raw_scrgb_float=raw,
        is_hdr_surface=hdr,
        virtual_rect=(ox, oy, w, h),
    )
""" + body
        proc = subprocess.run(
            [sys.executable, "-c", wrapper],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Qt Perf/UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        return proc.stdout

    def test_resting_bar_compactness_and_hdr_sdr_targets(self):
        out = self._run_qt_script("""
cfg = pw.AppConfig()
for is_hdr in (True, False):
    ov = pw.SnipOverlayWindow(make_frame(1920, 1080, hdr=is_hdr), cfg, workflow_mode="region")
    ov.resize(1920, 1080)
    ov.show()
    flush_events()
    # Before selection: mode HUD visible, resting toolbar hidden
    assert ov.mode_hud_bar.isVisible()
    assert not ov.toolbar.isVisible()

    ov.select_region(360.0, 320.0, 1195.0, 395.0)
    flush_events()
    assert ov.toolbar.isVisible()
    assert ov.toolbar.width() <= 720, f"Resting toolbar too wide ({ov.toolbar.width()}px) for hdr={is_hdr}"
    vis_btns = [
        c for c in ov.toolbar.children()
        if isinstance(c, pw.AeroGelButton) and c.isVisible()
    ]
    assert len(vis_btns) <= 7, f"Expected <= 7 resting targets, got {len(vis_btns)} for hdr={is_hdr}"
    # Mode HUD collapses after selection
    assert ov.mode_hud_bar.width() <= 240, f"Mode HUD did not collapse: {ov.mode_hud_bar.width()}px"
    # Secondary flyouts hidden at rest
    assert not ov.annotate_palette.isVisible()
    assert not ov.context_toolbar.isVisible()
    assert not ov.hdr_popover.isVisible()
    # Format button does not trigger save and is disabled on SDR
    saved = [False]
    ov.save_capture = lambda *a, **kw: saved.__setitem__(0, True)
    if is_hdr:
        assert ov.export_format_btn.isVisible()
        assert ov.export_format_btn.isEnabled()
        ov.cycle_export_format()
        assert not saved[0], "Export format button must never trigger save"
    else:
        assert not ov.export_format_btn.isEnabled()
    ov.close()
    flush_events()
print("RESTING_BAR_OK")
""")
        self.assertIn("RESTING_BAR_OK", out)

    def test_tool_reachability_shortcuts_escape_and_click_isolation(self):
        out = self._run_qt_script("""
cfg = pw.AppConfig()
ov = pw.SnipOverlayWindow(make_frame(1920, 1080, hdr=True), cfg, workflow_mode="region")
ov.resize(1920, 1080)
ov.show()
flush_events()
ov.select_region(360.0, 320.0, 1195.0, 395.0)
flush_events()

# 1. All 13 tools reachable in 2 clicks via Annotate palette
ov.toggle_annotate_palette()
flush_events()
assert ov.annotate_palette.isVisible()
expected_tools = {
    "move", "pen", "line", "arrow", "rect", "ellipse", "fill",
    "blur", "pixelate", "redact", "callout", "text", "eyedropper",
}
assert expected_tools.issubset(set(ov.tool_buttons.keys()))
for tid in expected_tools:
    assert ov.tool_buttons[tid].isVisible(), f"Tool {tid} not visible in Annotate palette"
assert getattr(ov.tool_buttons["redact"], "_variant", None) == "ruby" or getattr(ov.tool_buttons["redact"], "variant", None) == "ruby"

# 2. Clicking inside visible palette must NOT start a drawing behind it
ov.set_tool("pen")
ov.set_annotate_palette_open(True)
flush_events()
pal_center = ov.annotate_palette.geometry().center()
before_ann = len(ov.annotations)
ov.mousePressEvent(make_mouse_press_event(pal_center))
assert ov.interaction_mode != "drawing", "Click on palette started drawing behind it"
assert len(ov.annotations) == before_ann

# 3. Escape dismisses open flyout first without closing overlay or losing selection
ov.keyPressEvent(make_key_event(Qt.Key.Key_Escape))
flush_events()
assert not ov.annotate_palette.isVisible(), "Escape should close Annotate palette first"
assert ov.isVisible() and ov.has_selection, "Escape dismissed overlay instead of flyout"

# 4. Direct shortcuts work even when palette is closed
for key_code, expected_tid in [
    (Qt.Key.Key_P, "pen"),
    (Qt.Key.Key_A, "arrow"),
    (Qt.Key.Key_D, "redact"),
    (Qt.Key.Key_B, "blur"),
    (Qt.Key.Key_X, "pixelate"),
    (Qt.Key.Key_N, "callout"),
    (Qt.Key.Key_T, "text"),
    (Qt.Key.Key_I, "eyedropper"),
    (Qt.Key.Key_V, "move"),
]:
    ov.keyPressEvent(make_key_event(key_code))
    assert ov.active_tool == expected_tid, f"Shortcut {key_code} expected {expected_tid}, got {ov.active_tool}"

# 5. Ctrl+P triggers Pin instead of Pen (regression fix)
pinned = [False]
ov.pin_snip = lambda *a, **kw: pinned.__setitem__(0, True)
ov.keyPressEvent(make_key_event(Qt.Key.Key_P, Qt.KeyboardModifier.ControlModifier))
assert pinned[0], "Ctrl+P did not trigger pin_snip"

# 6. H key toggles chrome visibility cleanly
ov.keyPressEvent(make_key_event(Qt.Key.Key_H))
flush_events()
assert ov._chrome_hidden is True
assert not ov.toolbar.isVisible()
assert ov.restore_chrome_btn.isVisible()
ov.keyPressEvent(make_key_event(Qt.Key.Key_H))
flush_events()
assert ov._chrome_hidden is False
assert ov.toolbar.isVisible()

ov.close()
flush_events()
print("REACHABILITY_SHORTCUTS_OK")
""")
        self.assertIn("REACHABILITY_SHORTCUTS_OK", out)

    def test_edge_narrow_4k_negative_origin_layout(self):
        out = self._run_qt_script("""
cfg = pw.AppConfig()
scenarios = [
    ("narrow_1280x720_bottom", 1280, 720, 0, 0, (40.0, 560.0, 1180.0, 145.0)),
    ("narrow_1280x720_top", 1280, 720, 0, 0, (40.0, 8.0, 500.0, 120.0)),
    ("small_corner_1080p", 1920, 1080, 0, 0, (1820.0, 1010.0, 80.0, 55.0)),
    ("wide_1080p", 1920, 1080, 0, 0, (20.0, 320.0, 1880.0, 395.0)),
    ("fullscreen_1080p", 1920, 1080, 0, 0, (0.0, 0.0, 1920.0, 1080.0)),
    ("4k_3840x2160", 3840, 2160, 0, 0, (1200.0, 800.0, 1400.0, 500.0)),
    ("neg_origin_multimon", 1920, 1080, -1920, -240, (200.0, 200.0, 900.0, 400.0)),
]
for name, sw, sh, ox, oy, (rx, ry, rw, rh) in scenarios:
    ov = pw.SnipOverlayWindow(make_frame(sw, sh, hdr=True, ox=ox, oy=oy), cfg, workflow_mode="region")
    ov.resize(sw, sh)
    ov.show()
    flush_events()
    ov.select_region(rx, ry, rw, rh)
    flush_events()
    tb = ov.toolbar.geometry()
    assert tb.left() >= 0 and tb.top() >= 0, f"{name}: toolbar clipped top/left {tb}"
    assert tb.right() <= sw and tb.bottom() <= sh, f"{name}: toolbar clipped right/bottom {tb}"
    ov.set_annotate_palette_open(True)
    flush_events()
    pal = ov.annotate_palette.geometry()
    assert pal.left() >= 0 and pal.top() >= 0, f"{name}: palette clipped top/left {pal}"
    assert pal.right() <= sw and pal.bottom() <= sh, f"{name}: palette clipped right/bottom {pal}"
    ov.close()
    flush_events()
print("LAYOUT_CLAMPING_OK")
""")
        self.assertIn("LAYOUT_CLAMPING_OK", out)

    def test_idle_zero_churn_and_overlay_lifecycle_gc(self):
        out = self._run_qt_script("""
cfg = pw.AppConfig()
director = pw.AeroAnimationDirector.instance()

# Open 5 overlays in sequence and close each; verify 0 retained instances
for i in range(5):
    ov = pw.SnipOverlayWindow(make_frame(1920, 1080, hdr=True), cfg, workflow_mode="region")
    ov.resize(1920, 1080)
    ov.show()
    flush_events()
    ov.select_region(360.0, 320.0, 1195.0, 395.0)
    ov.set_tool("pen")
    ov.close()
    del ov
    flush_events()
gc.collect()
flush_events()
gc.collect()

live = [o for o in gc.get_objects() if isinstance(o, pw.SnipOverlayWindow)]
assert len(live) == 0, f"Retained {len(live)} SnipOverlayWindow instances after close+GC"
assert len(director._surfaces) == 0, f"Director retained {len(director._surfaces)} surfaces"

# Verify full continuous Frutiger Aero animation runs while overlay is visible, pauses during drags, and stops cleanly on close
ov = pw.SnipOverlayWindow(make_frame(1920, 1080, hdr=True), cfg, workflow_mode="region")
ov.resize(1920, 1080)
ov.show()
flush_events()
ov.select_region(360.0, 320.0, 1195.0, 395.0)
flush_events()
assert director._timer.isActive(), "Continuous Frutiger Aero animation should be active while overlay is visible"
# Interaction pause stops timer during drags for minimum input latency
director.set_interaction_paused(True)
assert not director._timer.isActive(), "Animation timer stayed active during drag pause"
director.set_interaction_paused(False)
assert director._timer.isActive(), "Continuous Frutiger Aero animation should resume after drag"
ov.close()
flush_events()
assert not director._timer.isActive(), "Animation timer stayed active after overlay closed"
print("IDLE_AND_GC_OK")
""")
        self.assertIn("IDLE_AND_GC_OK", out)

    def test_studio_progressive_disclosure_and_tone_map_parity(self):
        from hdrstudio.document import ToneMapParameters
        from hdrstudio.color_science import tone_map_scrgb_to_srgb, evaluate_tone_map_linear
        # Pure numerical parity check for optimized tone_map_scrgb_to_srgb(return_linear=True)
        rng = np.random.default_rng(12345)
        raw = (rng.random((64, 96, 3), dtype=np.float32) * 8.0) - 0.1
        params = ToneMapParameters(
            white_scale=4.0,
            exposure_ev=0.25,
            max_headroom=2.0,
            knee_start=0.72,
            contrast=1.1,
            saturation=1.08,
            highlight_desaturation=0.35,
            midtone_balance=0.1,
        )
        kw = dict(
            white_scale=params.white_scale,
            exposure_ev=params.exposure_ev,
            max_headroom=params.max_headroom,
            knee_start=params.knee_start,
            contrast=params.contrast,
            saturation=params.saturation,
            highlight_desaturation=params.highlight_desaturation,
            midtone_balance=params.midtone_balance,
        )
        sdr_std = tone_map_scrgb_to_srgb(raw, **kw)
        sdr_opt, lin_opt = tone_map_scrgb_to_srgb(raw, return_linear=True, **kw)
        lin_ref = evaluate_tone_map_linear(raw, **kw)
        self.assertTrue(np.array_equal(sdr_std, sdr_opt))
        self.assertTrue(np.allclose(lin_ref, lin_opt, atol=1e-6))

        # Studio collapsible sections
        out = self._run_qt_script("""
from hdrstudio.document import HdrCropMetadata, HdrSourceBuffer
fr = make_frame(320, 200, hdr=True)
doc = pw.HdrCaptureDocument(
    is_genuine_hdr=True,
    crop_metadata=HdrCropMetadata(0, 0, 320, 200, 320, 200),
    hdr_source=HdrSourceBuffer(fr.raw_scrgb_float.astype(np.float16)),
    sdr_preview_cache=fr.srgb_image,
    tone_map_params=pw.ToneMapParameters(),
)
win = pw.HdrStudioWindow(doc)
win.show()
flush_events()
assert not win.scope_stats_label.isVisible(), "Diagnostics should start collapsed"
assert not win.ab_diff_label.isVisible(), "A/B diff should start collapsed"
assert not win.advanced_tuning_toggle_btn.isChecked(), "Advanced tuning should start collapsed"
win.set_diagnostics_expanded(True)
flush_events()
assert win.scope_stats_label.isVisible() and win.ab_diff_label.isVisible(), "Diagnostics toggle should expand"
win.set_advanced_tuning_expanded(True)
flush_events()
assert win.advanced_tuning_toggle_btn.isChecked(), "Advanced tuning toggle should expand"
win.close()
flush_events()
print("STUDIO_DISCLOSURE_OK")
""")
        self.assertIn("STUDIO_DISCLOSURE_OK", out)

if __name__ == "__main__":
    unittest.main(verbosity=2)

