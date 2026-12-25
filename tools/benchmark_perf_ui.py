#!/usr/bin/env python3
"""
Repeatable Performance & UI Benchmark for Prismwake v0.3.0.
Runs identically on baseline and candidate project roots.
Measures with time.perf_counter() and time.process_time() (warmups + 30 samples for short actions;
3+ trials for slow jobs). Explicitly labels simulated Linux/Cairo paths vs native Windows paths.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any, Dict, List


def pct(vals: List[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 4)


def summarize(vals: List[float]) -> Dict[str, Any]:
    if not vals:
        return {"n": 0, "median_ms": 0.0, "p95_ms": 0.0, "min_ms": 0.0, "max_ms": 0.0}
    return {
        "n": len(vals),
        "median_ms": round(statistics.median(vals), 4),
        "p95_ms": pct(vals, 95.0),
        "min_ms": round(min(vals), 4),
        "max_ms": round(max(vals), 4),
    }


def measure_process_startup(project_root: Path, trials: int = 3) -> Dict[str, Any]:
    raw = []
    for _ in range(trials):
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", "import Prismwake; assert Prismwake.APP_VERSION == '0.3.0'"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
        )
        dt = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            raise RuntimeError(f"Startup probe failed: {proc.stderr}")
        raw.append(round(dt, 3))
    return {"trials_ms": raw, "median_ms": round(statistics.median(raw), 3)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--waterfall-exr", required=True)
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--idle-seconds", type=float, default=30.0)
    args = ap.parse_args()

    root = Path(args.project_root).resolve()
    waterfall_path = Path(args.waterfall_exr).resolve()
    sys.path[:0] = [str(root), str(root / "tests")]
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    simulated_qt = sys.platform != "win32"
    if simulated_qt:
        from qt_cairo_harness import install_qt_cairo_harness
        install_qt_cairo_harness()

    import numpy as np
    from PIL import Image, ImageDraw
    from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
    from PyQt6.QtWidgets import QApplication

    import Prismwake as pw
    import hdrstudio as hs
    from hdrstudio.exr_io import read_openexr_file
    from history.storage import ScreenshotHistoryStore
    from ocr.engine import recognize_image_ocr

    app = QApplication.instance() or QApplication([])

    results: Dict[str, Any] = {
        "label": args.label,
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "environment": {
            "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "python": sys.version.split()[0],
            "qt_binding": "Simulated Linux Cairo Harness (tests/qt_cairo_harness.py)" if simulated_qt else "Native PyQt6",
            "display_mode": "Synthetic offscreen (1080p 1920x1080 & 4K 3840x2160, 100% scale)" if simulated_qt else "Native Windows",
            "simulated": simulated_qt,
            "unmeasured_native_paths": [
                "Native Windows 11 DXGI Desktop Duplication capture latency",
                "Native Windows 11 PyQt6 GPU/DWM end-to-end presentation latency",
                "Packaged RapidOCR ONNX Runtime neural inference",
                "Native Windows WIC JXR hardware encoding",
                "Physical HDR monitor luminance verification",
            ] if simulated_qt else [],
        },
        "metrics": {},
    }

    # 1. Process startup (fresh subprocesses, 3 trials)
    results["metrics"]["process_startup"] = measure_process_startup(root, trials=3)

    # Helper to build deterministic synthetic HDR desktop frames
    def make_frame(w: int, h: int, *, hdr: bool = True) -> Any:
        rng = np.random.default_rng(42)
        yy = np.linspace(0.08, 0.85, h, dtype=np.float32)[:, None]
        xx = np.linspace(0.10, 0.70, w, dtype=np.float32)[None, :]
        rgb = np.empty((h, w, 3), dtype=np.uint8)
        rgb[..., 0] = np.clip((yy * 0.4 + xx * 0.6) * 255.0, 0, 255).astype(np.uint8)
        rgb[..., 1] = np.clip((yy * 0.7 + 0.15) * 255.0, 0, 255).astype(np.uint8)
        rgb[..., 2] = np.clip((0.85 - xx * 0.5) * 255.0, 0, 255).astype(np.uint8)
        # Add deterministic window-like dark panel + bright text stripes
        rgb[h // 6 : (5 * h) // 6, w // 6 : (5 * w) // 6] = [28, 34, 44]
        rgb[h // 4 : h // 4 + 24, w // 4 : w // 2] = [235, 245, 255]
        raw_scrgb = None
        if hdr:
            raw_scrgb = (rgb.astype(np.float32) / 255.0) * 2.5
            # Add bright HDR specular band
            raw_scrgb[h // 4 : h // 4 + 24, w // 4 : w // 2] = 6.0
        return pw.CapturedFrame(
            srgb_image=rgb,
            raw_scrgb_float=raw_scrgb,
            is_hdr_surface=hdr,
            detected_white_scale=3.5 if hdr else 1.0,  # 280 nits HDR
            virtual_rect=(0, 0, w, h),
            monitor_dpi_scale=1.0,
            full_width=w,
            full_height=h,
        )

    class _MouseEv:
        def __init__(self, x: float, y: float, btn=Qt.MouseButton.LeftButton):
            self._pos = QPointF(x, y)
            self._btn = btn
        def position(self): return self._pos
        def button(self): return self._btn
        def modifiers(self): return Qt.KeyboardModifier.NoModifier

    class _PaintEv:
        def __init__(self, rc: QRect): self._rc = rc
        def rect(self): return self._rc

    cfg = pw.AppConfig()
    cfg.animation_intensity = "medium"
    cfg.glass_transparency = 72
    pw.AeroAnimationDirector.instance().apply_config_flags(cfg)

    # 2. First usable overlay + capture-to-first-paint + drag + pen + annotation move + toolbar reposition (1080p & 4K)
    for res_name, (w, h) in [("1080p", (1920, 1080)), ("4k", (3840, 2160))]:
        frame = make_frame(w, h, hdr=True)
        # First usable overlay + first paint (3 warmups, 10 samples for 1080p, 5 for 4k)
        n_open = 10 if res_name == "1080p" else 5
        open_ms = []
        first_paint_ms = []
        for i in range(n_open + 2):
            t0 = time.perf_counter()
            ov = pw.SnipOverlayWindow(frame, cfg, t_trigger_start=t0, workflow_mode="region")
            ov.resize(w, h)
            ov.show()
            t_usable = (time.perf_counter() - t0) * 1000.0
            t_p0 = time.perf_counter()
            ov.paintEvent(_PaintEv(QRect(0, 0, w, h)))
            t_fp = (time.perf_counter() - t_p0) * 1000.0
            if i >= 2:
                open_ms.append(t_usable)
                first_paint_ms.append(t_fp)
            ov.close()

        # Interactive benchmarks on a live overlay
        ov = pw.SnipOverlayWindow(frame, cfg, workflow_mode="region")
        ov.resize(w, h)
        ov.show()
        ov.paintEvent(_PaintEv(QRect(0, 0, w, h)))

        # Measure UI resting metrics on 1080p with 1195x395 selection
        if res_name == "1080p":
            mode_hud_w_before = int(ov.mode_hud_bar.width()) if hasattr(ov, "mode_hud_bar") else 0
            ov.select_region(360.0, 320.0, 1195.0, 395.0)
            if hasattr(ov, "toolbar") and ov.toolbar.layout() is not None:
                ov.toolbar.layout().activate()
                ov.toolbar.adjustSize()
            tb_w = int(ov.toolbar.width())
            visible_targets = 0
            for ch in ov.toolbar.children():
                if hasattr(ch, "isVisible") and ch.isVisible() and hasattr(ch, "clicked"):
                    visible_targets += 1
            mode_hud_w_after = int(ov.mode_hud_bar.width()) if (hasattr(ov, "mode_hud_bar") and ov.mode_hud_bar.isVisible()) else 0
            results["metrics"]["ui_chrome_1080p"] = {
                "resting_toolbar_width_px": tb_w,
                "resting_visible_button_targets": visible_targets,
                "mode_hud_width_before_px": mode_hud_w_before,
                "mode_hud_width_after_px": mode_hud_w_after,
            }

        # Selection drag (30 move samples + paint)
        drag_ms = []
        drag_dirty_ratios = []
        # Instrument update() to capture dirty rect passed by mouseMoveEvent
        last_dirty = [QRect(0, 0, w, h)]
        orig_update = ov.update
        def spy_update(*u_args):
            if u_args and isinstance(u_args[0], QRect):
                last_dirty[0] = QRect(u_args[0])
            else:
                last_dirty[0] = QRect(0, 0, w, h)
            return orig_update(*u_args)
        ov.update = spy_update  # type: ignore[method-assign]

        ov.has_selection = False
        ov.mousePressEvent(_MouseEv(200.0, 200.0))
        for i in range(35):
            t0 = time.perf_counter()
            ov.mouseMoveEvent(_MouseEv(220.0 + i * 25.0, 220.0 + i * 12.0))
            ov.paintEvent(_PaintEv(last_dirty[0]))
            dt = (time.perf_counter() - t0) * 1000.0
            if i >= 5:
                drag_ms.append(dt)
                area = max(0, last_dirty[0].width()) * max(0, last_dirty[0].height())
                drag_dirty_ratios.append(area / float(w * h))
        ov.mouseReleaseEvent(_MouseEv(220.0 + 34 * 25.0, 220.0 + 34 * 12.0))

        # Add 15 committed annotations so pen latency tests realistic cache workload
        ov.set_tool("pen")
        for k in range(15):
            it = pw.AnnotationItem(
                tool="pen",
                color="#00E5FF",
                thickness=4,
                points=[(240.0 + k * 20.0, 240.0), (260.0 + k * 20.0, 320.0), (290.0 + k * 20.0, 300.0)],
            )
            ov.annotations.append(it)
        ov._rebuild_committed_annotations_cache()

        # Pen draw (30 move samples + paint)
        pen_ms = []
        pen_dirty_ratios = []
        ov.mousePressEvent(_MouseEv(300.0, 300.0))
        for i in range(35):
            t0 = time.perf_counter()
            ov.mouseMoveEvent(_MouseEv(305.0 + i * 8.0, 305.0 + (i % 5) * 6.0))
            ov.paintEvent(_PaintEv(last_dirty[0]))
            dt = (time.perf_counter() - t0) * 1000.0
            if i >= 5:
                pen_ms.append(dt)
                area = max(0, last_dirty[0].width()) * max(0, last_dirty[0].height())
                pen_dirty_ratios.append(area / float(w * h))
        ov.mouseReleaseEvent(_MouseEv(305.0 + 34 * 8.0, 315.0))

        # Annotation drag (30 move samples + paint)
        ann_move_ms = []
        ov.set_tool("move")
        target_ann = ov.annotations[-1]
        ov.interaction_mode = "moving_annotation"
        ov.dragging_annotation = target_ann
        ov.annotation_drag_last_pos = QPointF(300.0, 300.0)
        for i in range(35):
            t0 = time.perf_counter()
            ov.mouseMoveEvent(_MouseEv(302.0 + i * 3.0, 302.0 + i * 2.0))
            ov.paintEvent(_PaintEv(last_dirty[0]))
            dt = (time.perf_counter() - t0) * 1000.0
            if i >= 5:
                ann_move_ms.append(dt)
        ov.mouseReleaseEvent(_MouseEv(404.0, 370.0))

        # Toolbar tool switching / backdrop sampling count (30 switches)
        sample_calls = [0]
        orig_sample = ov._sample_frosted_region
        def spy_sample(rc):
            sample_calls[0] += 1
            return orig_sample(rc)
        ov._sample_frosted_region = spy_sample  # type: ignore[method-assign]
        if hasattr(ov, "toolbar"):
            ov.toolbar._backdrop_provider = spy_sample
        if hasattr(ov, "context_toolbar"):
            ov.context_toolbar._backdrop_provider = spy_sample
        if hasattr(ov, "mode_hud_bar"):
            ov.mode_hud_bar._backdrop_provider = spy_sample

        switch_ms = []
        tools_cycle = ["arrow", "pen", "rect", "redact", "blur", "move"]
        for i in range(35):
            t0 = time.perf_counter()
            ov.set_tool(tools_cycle[i % len(tools_cycle)])
            if ov.toolbar.isVisible():
                ov.toolbar.paintEvent(_PaintEv(ov.toolbar.rect()))
            if hasattr(ov, "context_toolbar") and ov.context_toolbar.isVisible():
                ov.context_toolbar.paintEvent(_PaintEv(ov.context_toolbar.rect()))
            dt = (time.perf_counter() - t0) * 1000.0
            if i >= 5:
                switch_ms.append(dt)

        ov.close()
        results["metrics"][f"overlay_{res_name}"] = {
            "first_usable_overlay": summarize(open_ms),
            "capture_to_first_paint": summarize(first_paint_ms),
            "selection_drag_frame": summarize(drag_ms),
            "selection_drag_dirty_area_ratio_median": round(statistics.median(drag_dirty_ratios), 5),
            "pen_draw_frame": summarize(pen_ms),
            "pen_draw_dirty_area_ratio_median": round(statistics.median(pen_dirty_ratios), 5),
            "annotation_move_frame": summarize(ann_move_ms),
            "tool_switch_and_reposition": summarize(switch_ms),
            "backdrop_resample_calls_during_35_switches": sample_calls[0],
        }

    # 3. 30-second representative idle interval (timer ticks, caustic synths, CPU time)
    frame_1080 = make_frame(1920, 1080, hdr=True)
    ov_idle = pw.SnipOverlayWindow(frame_1080, cfg, workflow_mode="region")
    ov_idle.resize(1920, 1080)
    ov_idle.show()
    ov_idle.select_region(360.0, 320.0, 1195.0, 395.0)
    ov_idle.paintEvent(_PaintEv(QRect(0, 0, 1920, 1080)))
    if ov_idle.toolbar.isVisible():
        ov_idle.toolbar.paintEvent(_PaintEv(ov_idle.toolbar.rect()))

    director = pw.AeroAnimationDirector.instance()
    idle_ticks = 0
    idle_caustic_synths = 0
    idle_toolbar_paints = 0
    orig_synth = pw.AquaOpticalFieldRenderer.synthesize_rgba_field
    def spy_synth(self_r, *a, **kw):
        nonlocal idle_caustic_synths
        idle_caustic_synths += 1
        return orig_synth(self_r, *a, **kw)
    pw.AquaOpticalFieldRenderer.synthesize_rgba_field = spy_synth  # type: ignore[method-assign]

    cpu_0 = time.process_time()
    # Simulate 30s of 33ms timer ticks (909 ticks) if timer is active, driving real _on_tick + paints
    total_slots = int(round(args.idle_seconds / 0.033))
    for _ in range(total_slots):
        if director._safe_timer_is_active():
            idle_ticks += 1
            director._on_tick()
            for bar in (ov_idle.toolbar, getattr(ov_idle, "context_toolbar", None), getattr(ov_idle, "mode_hud_bar", None)):
                if bar is not None and bar.isVisible() and getattr(bar, "_water_dirty", False):
                    bar.paintEvent(_PaintEv(bar.rect()))
                    idle_toolbar_paints += 1
    cpu_idle_ms = (time.process_time() - cpu_0) * 1000.0
    pw.AquaOpticalFieldRenderer.synthesize_rgba_field = orig_synth  # type: ignore[method-assign]
    ov_idle.close()
    results["metrics"]["idle_30s"] = {
        "simulated_duration_sec": args.idle_seconds,
        "timer_ticks": idle_ticks,
        "caustic_syntheses": idle_caustic_synths,
        "toolbar_repaints": idle_toolbar_paints,
        "cpu_time_ms": round(cpu_idle_ms, 3),
        "timer_active_after_close": bool(director._safe_timer_is_active()),
    }

    # 4. Peak & retained memory + leak check across 5 open/edit/close cycles
    gc.collect()
    tracemalloc.start()
    snap_start = tracemalloc.take_snapshot()
    for cyc in range(5):
        ov_c = pw.SnipOverlayWindow(make_frame(1920, 1080, hdr=True), cfg, workflow_mode="region")
        ov_c.resize(1920, 1080)
        ov_c.show()
        ov_c.select_region(300.0, 240.0, 800.0, 400.0)
        ov_c.set_tool("pen")
        ov_c.annotations.append(pw.AnnotationItem(tool="pen", color="#00E5FF", thickness=4, points=[(320.0, 260.0), (420.0, 340.0)]))
        ov_c.paintEvent(_PaintEv(QRect(0, 0, 1920, 1080)))
        ov_c.close()
        del ov_c
        gc.collect()
    cur_mem, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    results["metrics"]["memory_and_lifecycle"] = {
        "cycles": 5,
        "traced_retained_mb": round(cur_mem / (1024 * 1024), 3),
        "traced_peak_mb": round(peak_mem / (1024 * 1024), 3),
        "process_max_rss_mb": round(rss_kb / 1024.0, 2),
        "live_overlay_instances_after_close": len(pw._LIVE_OVERLAY_INSTANCES),
        "director_registered_surfaces_after_close": len(director._surfaces),
    }

    # 5. HDR Studio preview response on waterfall.exr (644 nits peak / 320 nits SDR white)
    wf_img = read_openexr_file(waterfall_path).rgb_pixels
    wf_h, wf_w, _ = wf_img.shape
    wf_doc = hs.HdrCaptureDocument(
        is_genuine_hdr=True,
        crop_metadata=hs.HdrCropMetadata(0, 0, wf_w, wf_h, wf_w, wf_h),
        tone_map_params=hs.ToneMapParameters(white_scale=320.0 / 80.0, max_headroom=644.0 / 320.0),
        hdr_source=hs.HdrSourceBuffer(wf_img.astype(np.float32)),
    )
    studio = hs.HdrStudioWindow(wf_doc)
    proxy_ms = []
    full_ms = []
    for i in range(12):
        studio.set_parameter("exposure_ev", -0.5 + i * 0.1)
        t0 = time.perf_counter()
        studio.render_preview_sync(is_proxy=True)
        dt_p = (time.perf_counter() - t0) * 1000.0
        t1 = time.perf_counter()
        res_f = studio.render_preview_sync(is_proxy=False)
        dt_f = (time.perf_counter() - t1) * 1000.0
        if i >= 2:
            proxy_ms.append(dt_p)
            full_ms.append(dt_f)
    wf_arr = getattr(res_f, "sdr_rgb_u8", None) if res_f is not None else None
    if wf_arr is None and res_f is not None: wf_arr = getattr(res_f, "display_rgb_u8", None)
    wf_preview_sha = hashlib.sha256(wf_arr.tobytes()).hexdigest() if wf_arr is not None else ""
    studio.close()
    wf_doc.release()
    results["metrics"]["studio_waterfall"] = {
        "image_size": f"{wf_w}x{wf_h}",
        "proxy_preview": summarize(proxy_ms),
        "full_preview": summarize(full_ms),
        "deterministic_sdr_sha256": wf_preview_sha,
    }

    # 6. History open (60 items) & scroll/thumbnail prioritize
    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        store = ScreenshotHistoryStore(root_dir=td / "hist")
        sample_img = Image.fromarray(make_frame(1920, 1080, hdr=False).srgb_image[:240, :320], mode="RGB")
        for idx in range(60):
            store.record_capture(sample_img, title=f"Capture_{idx:03d}")
        open_h_ms = []
        for t in range(3):
            t0 = time.perf_counter()
            entries = store.search_entries("")
            dt = (time.perf_counter() - t0) * 1000.0
            open_h_ms.append(round(dt, 3))
        results["metrics"]["history_60_items"] = {
            "entry_count": len(entries),
            "search_load_trials_ms": open_h_ms,
            "search_load_median_ms": round(statistics.median(open_h_ms), 3),
        }

    # 7. Cold & Warm OCR (Tesseract offline)
    ocr_img = Image.new("RGB", (420, 96), (255, 255, 255))
    dr = ImageDraw.Draw(ocr_img)
    dr.text((18, 28), "Prismwake HDR 2026 Ready", fill=(10, 10, 10))
    
    t_cold0 = time.perf_counter()
    ocr_res_cold = recognize_image_ocr(ocr_img)
    cold_ocr_ms = (time.perf_counter() - t_cold0) * 1000.0
    warm_ocr_ms = []
    for _ in range(3):
        t_w0 = time.perf_counter()
        recognize_image_ocr(ocr_img)
        warm_ocr_ms.append(round((time.perf_counter() - t_w0) * 1000.0, 3))
    results["metrics"]["ocr_tesseract_offline"] = {
        "ok": bool(ocr_res_cold.ok),
        "cold_ms": round(cold_ocr_ms, 3),
        "warm_trials_ms": warm_ocr_ms,
        "warm_median_ms": round(statistics.median(warm_ocr_ms), 3),
        "rapidocr_neural_status": "UNMEASURED (Linux sandbox; native Windows packaged ONNX runtime required)",
    }

    # 8. PNG & Dual PNG+EXR Export (1080p, 3 trials + deterministic pixel hash)
    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        doc_exp = hs.HdrCaptureDocument(
            is_genuine_hdr=True,
            crop_metadata=hs.HdrCropMetadata(0, 0, 1920, 1080, 1920, 1080),
            tone_map_params=hs.ToneMapParameters(white_scale=2.5, max_headroom=644.0 / 320.0),
            hdr_source=hs.HdrSourceBuffer(make_frame(1920, 1080, hdr=True).raw_scrgb_float.copy()),
        )
        dual_ms = []
        png_sha = ""
        exr_sha = ""
        for t in range(3):
            t0 = time.perf_counter()
            ex_res = hs.execute_hdr_studio_export(
                hdr_doc=doc_exp,
                export_format="dual_png_exr",
                save_dir=td,
                prefix=f"bench_{t}",
            )
            dt = (time.perf_counter() - t0) * 1000.0
            assert ex_res.ok and ex_res.sdr_png_path and ex_res.hdr_exr_path
            dual_ms.append(round(dt, 3))
            if t == 0:
                png_arr = np.array(Image.open(ex_res.sdr_png_path).convert("RGB"), dtype=np.uint8)
                png_sha = hashlib.sha256(png_arr.tobytes()).hexdigest()
                exr_arr = read_openexr_file(ex_res.hdr_exr_path).rgb_pixels
                exr_sha = hashlib.sha256(exr_arr.tobytes()).hexdigest()
        doc_exp.release()
        results["metrics"]["export_1080p_dual_png_exr"] = {
            "trials_ms": dual_ms,
            "median_ms": round(statistics.median(dual_ms), 3),
            "deterministic_png_rgb_sha256": png_sha,
            "deterministic_exr_f16_sha256": exr_sha,
        }

    out_p = Path(args.out_json)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"Benchmark ({args.label}) written to {out_p}")


if __name__ == "__main__":
    main()
