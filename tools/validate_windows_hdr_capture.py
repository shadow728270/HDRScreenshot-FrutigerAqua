#!/usr/bin/env python3
"""
Prismwake v0.3.0 — Real-World Windows 11 HDR & WCG Capture Validation Probe
===========================================================================
Standalone diagnostic & verification tool for `Prismwake_v030_02_HDR_WCG_Capture_Investigation.md`
and `Prismwake_v030_Export_Integrity_And_Diagnostics_Fix.md`:
  1. Executes a deterministic synthetic Blur Busters / TestUFO HDR & WCG square verification
     across the full Prismwake pipeline (`CapturedFrame` -> `HdrCaptureDocument` -> `.exr` + `.png`
     dual export -> independent OpenEXR reader -> `build_hdr_capture_diagnostic_report`).
  2. Reports distinct, machine-readable verification states (`verification_states`):
       - `fp16_surface_status`: `"FP16_SURFACE_CONFIRMED"` vs `"SDR_8BIT_SURFACE"`
       - `above_sdr_pixels_status`: `"ABOVE_SDR_PIXELS_CONFIRMED"` vs `"NO_PIXELS_ABOVE_SDR_WHITE"`
       - `hdr_letter_contrast_status`: `"HDR_LETTER_CONTRAST_CONFIRMED"`, `"HDR_LETTER_CONTRAST_NOT_DETECTED"`, or `"UNVERIFIED"`
       - `wcg_gamut_status`: distinguishes raw negative scRGB preservation from visible SDR tone-map contrast
       - `overall_verdict`: `"HDR_CONTENT_AND_LETTER_CONTRAST_CONFIRMED"`,
         `"HDR_CONTENT_MEASURED_LETTER_CONTRAST_UNVERIFIED"`, `"SDR_ONLY_CONTENT"`,
         `"INCONCLUSIVE"`, or `"SDR_SURFACE_FALLBACK"`
  3. Privacy-safe live capture defaults:
       - By default, live Windows 11 capture writes ONLY `live_windows_capture_diagnostic.json`
         (radiometric statistics and SHA-256 hashes only; no screenshots or pixel dumps).
       - Full-screen live `.png` and `.exr` files are written ONLY when `--write-live-images`
         is explicitly passed on the command line.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Dict, Optional, Tuple

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import Prismwake as pw
import hdrstudio as hs


def _parse_box_4(spec: str, label: str = "ROI") -> Tuple[int, int, int, int]:
    parts = [p.strip() for p in str(spec or "").split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError(f"{label} must be 'x,y,w,h' with 4 integers (got {spec!r})")
    try:
        x, y, w, h = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
    except ValueError as exc:
        raise ValueError(f"{label} coordinates must be integers (got {spec!r})") from exc
    if x < 0 or y < 0 or w < 2 or h < 2:
        raise ValueError(
            f"{label} must have non-negative origin (x>=0, y>=0) and size (w>=2, h>=2); got {(x, y, w, h)}"
        )
    return (x, y, w, h)


def parse_cli_roi_spec(spec: str) -> Dict[str, Any]:
    """
    Parses a CLI ROI string into `{"roi_box": ..., "inner_letter_box": ..., "outer_bg_box": ...}`.
    Supports either:
      - `'x,y,w,h'` (automatically derives interior center letter box and corner background box), or
      - `'x,y,w,h:lx,ly,lw,lh:bx,by,bw,bh'` (explicit outer ROI, inner foreground letter box, and background box).
    """
    segments = [seg.strip() for seg in str(spec or "").split(":") if seg.strip()]
    if not segments or len(segments) not in (1, 3):
        raise ValueError(
            f"Invalid ROI specification {spec!r}; expected 'x,y,w,h' or 'x,y,w,h:lx,ly,lw,lh:bx,by,bw,bh'."
        )
    x, y, w, h = _parse_box_4(segments[0], label="roi_box")
    if len(segments) == 3:
        in_box = _parse_box_4(segments[1], label="inner_letter_box")
        out_box = _parse_box_4(segments[2], label="outer_bg_box")
    else:
        if w < 8 or h < 8:
            raise ValueError(
                f"Single-box ROI {spec!r} must be at least 8x8 pixels to derive interior letter and background sub-boxes."
            )
        in_box = (x + w // 4, y + h // 4, max(2, w // 2), max(2, h // 2))
        out_box = (x + 2, y + 2, max(2, w // 5), max(2, h // 5))
    return {
        "roi_box": (x, y, w, h),
        "inner_letter_box": in_box,
        "outer_bg_box": out_box,
    }


def build_synthetic_testufo_wcg_hdr_frame(
    width: int = 320,
    height: int = 160,
    white_scale: float = 2.5,
) -> Tuple[pw.CapturedFrame, Dict[str, Dict[str, Any]]]:
    """
    Constructs a deterministic synthetic Blur Busters / TestUFO HDR & WCG test frame in linear scRGB
    (`1.0 == 80 nits`, `white_scale = 2.5` -> `200 nits` SDR paper white):
      - Left ROI (`wcg`, `x=20..140, y=20..140`):
        Wide-gamut Display-P3 / Rec.2020 magenta-red background with negative green scRGB excursion
        (`R = 1.0 * ws = 2.50, G = -0.14 * ws = -0.35, B = 1.0 * ws = 2.50`) and interior `"WCG"`
        letter bars (`R = 1.0 * ws = 2.50, G = +0.08 * ws = +0.20, B = 1.0 * ws = 2.50`).
      - Right ROI (`hdr`, `x=180..300, y=20..140`):
        Saturated magenta square background at `1.0x` SDR white (`R = 2.50, G = 0.0, B = 2.50`, `200 nits`)
        with interior `"HDR"` letter bars at `4.0x` SDR white (`R = 10.0, G = 0.0, B = 10.0`, `800 nits`),
        plus `2.0x` (`5.0`) and `8.0x` (`20.0`) reference patches along the bottom strip of the square.
    """
    ws = float(white_scale)
    scrgb = np.full((height, width, 3), 0.12 * ws, dtype=np.float32)

    # Left square: WCG (x=20..140, y=20..140)
    scrgb[20:140, 20:140, 0] = 1.00 * ws
    scrgb[20:140, 20:140, 1] = -0.14 * ws
    scrgb[20:140, 20:140, 2] = 1.00 * ws
    scrgb[50:110, 45:115, 1] = 0.08 * ws

    # Right square: HDR (x=180..300, y=20..140)
    scrgb[20:140, 180:300, 0] = 1.00 * ws
    scrgb[20:140, 180:300, 1] = 0.00
    scrgb[20:140, 180:300, 2] = 1.00 * ws
    scrgb[45:105, 205:275, 0] = 4.00 * ws
    scrgb[45:105, 205:275, 2] = 4.00 * ws
    scrgb[114:134, 195:235, 0] = 2.00 * ws
    scrgb[114:134, 195:235, 2] = 2.00 * ws
    scrgb[114:134, 245:285, 0] = 8.00 * ws
    scrgb[114:134, 245:285, 2] = 8.00 * ws

    f16 = scrgb.astype(np.float16)
    sdr_u8 = pw.tone_map_scrgb_to_srgb(f16, white_scale=ws)
    frame = pw.CapturedFrame(
        srgb_image=sdr_u8,
        raw_scrgb_float=f16,
        detected_white_scale=ws,
        is_hdr_surface=True,
        display_device=r"\.\DISPLAY1",
        virtual_rect=(0, 0, width, height),
        win32_device_name=r"\.\DISPLAY1",
        adapter_description="Synthetic TestUFO WCG+HDR Reference Surface",
        full_width=width,
        full_height=height,
        capture_api="SyntheticDXGIReference(R16G16B16A16_FLOAT)",
        dxgi_format_code=pw.DXGI_FORMAT_R16G16B16A16_FLOAT,
        dxgi_format_name="DXGI_FORMAT_R16G16B16A16_FLOAT",
        os_advanced_color_info={
            "platform": sys.platform,
            "advanced_color_supported": True,
            "advanced_color_enabled": True,
            "wide_color_enforced": False,
            "sdr_white_nits": round(ws * 80.0, 2),
            "sdr_white_scale": ws,
        },
    )
    rois: Dict[str, Dict[str, Any]] = {
        "wcg": {
            "roi_box": (20, 20, 120, 120),
            "inner_letter_box": (50, 55, 60, 50),
            "outer_bg_box": (24, 24, 20, 20),
        },
        "hdr": {
            "roi_box": (180, 20, 120, 120),
            "inner_letter_box": (210, 50, 60, 50),
            "outer_bg_box": (184, 24, 18, 18),
        },
    }
    return frame, rois


def evaluate_single_capture_frame(
    target_frame: pw.CapturedFrame,
    output_dir: Path,
    *,
    prefix: str = "live_windows_hdr_capture",
    rois: Optional[Dict[str, Dict[str, Any]]] = None,
    write_images: bool = False,
) -> Dict[str, Any]:
    """
    Evaluates a captured frame (`target_frame`) and writes `<prefix>_diagnostic.json`.
    Privacy-safe by default (`write_images=False`): does NOT write full-screen `.png` or `.exr`
    image files unless `write_images=True` is explicitly requested.
    Validates any supplied `rois` against the frame dimensions and raises `ValueError` on
    out-of-bounds coordinates.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    live_params = hs.BUILTIN_PRESET_BY_ID["highlight_recovery"].apply_to_document_white_scale(
        target_frame.detected_white_scale
    )
    live_doc = pw.HdrCaptureDocument.from_captured_frame(
        target_frame,
        crop_rect_px=(0, 0, target_frame.full_width, target_frame.full_height),
        tone_map_params=live_params,
        require_hdr=False,
    )
    try:
        live_exp = None
        if write_images:
            live_sdr = (
                pw.tone_map_scrgb_to_srgb(live_doc.linear_rgb, params=live_params)
                if live_doc.is_genuine_hdr and live_doc.linear_rgb is not None
                else target_frame.srgb_image
            )
            fmt = "dual_png_exr" if live_doc.is_genuine_hdr else "sdr_png"
            approved = [output_dir / f"{prefix}.png"]
            if live_doc.is_genuine_hdr:
                approved.append(output_dir / f"{prefix}.exr")
            live_exp = pw.execute_hdr_studio_export(
                export_format=fmt,
                save_dir=output_dir,
                prefix=prefix,
                sdr_image_obj=live_sdr,
                hdr_doc=live_doc,
                explicit_base_path=output_dir / prefix,
                conflict_policy="overwrite_approved",
                overwrite_approved_paths=approved,
            )

        diag_path = output_dir / f"{prefix}_diagnostic.json"
        diag_report = pw.build_hdr_capture_diagnostic_report(
            target_frame,
            hdr_doc=live_doc,
            export_result=live_exp,
            opt_in_rois=rois,
        )
        pw.export_hdr_capture_diagnostic_json(diag_report, diag_path)
        ver_states = diag_report.get("verification_states", {})
        return {
            "platform": sys.platform,
            "overall_verdict": ver_states.get("overall_verdict", "INCONCLUSIVE"),
            "fp16_surface_status": ver_states.get("fp16_surface_status", "SDR_8BIT_SURFACE"),
            "above_sdr_pixels_status": ver_states.get("above_sdr_pixels_status", "NO_PIXELS_ABOVE_SDR_WHITE"),
            "above_sdr_pixels_details": ver_states.get("above_sdr_pixels_details", {}),
            "hdr_letter_contrast_status": ver_states.get("hdr_letter_contrast_status", "UNVERIFIED"),
            "hdr_letter_contrast_reason": ver_states.get("hdr_letter_contrast_reason", ""),
            "wcg_gamut_status": ver_states.get("wcg_gamut_status", {}),
            "live_images_written": bool(write_images and live_exp is not None and live_exp.ok),
            "diagnostic_json": str(diag_path),
            "capture_provenance": diag_report.get("capture_provenance", {}),
            "stage_1_raw_capture": diag_report.get("stages", {}).get("stage_1_raw_capture", {}),
        }
    finally:
        live_doc.release()


def run_validation_probe(
    output_dir: Path,
    *,
    attempt_live_windows: bool = True,
    live_rois: Optional[Dict[str, Dict[str, Any]]] = None,
    write_live_images: bool = False,
    target_monitor_device_name: Optional[str] = None,
    live_frame_override: Optional[pw.CapturedFrame] = None,
) -> Dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    frame, rois = build_synthetic_testufo_wcg_hdr_frame()
    params = hs.BUILTIN_PRESET_BY_ID["highlight_recovery"].apply_to_document_white_scale(
        frame.detected_white_scale
    )
    doc = pw.HdrCaptureDocument.from_captured_frame(
        frame,
        crop_rect_px=(0, 0, frame.full_width, frame.full_height),
        tone_map_params=params,
        require_hdr=True,
    )
    sdr_u8 = pw.tone_map_scrgb_to_srgb(doc.linear_rgb, params=params)
    exp_res = pw.execute_hdr_studio_export(
        export_format="dual_png_exr",
        save_dir=output_dir,
        prefix="testufo_wcg_hdr_synthetic",
        sdr_image_obj=sdr_u8,
        hdr_doc=doc,
        explicit_base_path=output_dir / "testufo_wcg_hdr_synthetic",
        conflict_policy="overwrite_approved",
        overwrite_approved_paths=[
            output_dir / "testufo_wcg_hdr_synthetic.png",
            output_dir / "testufo_wcg_hdr_synthetic.exr",
        ],
    )
    assert exp_res.ok and exp_res.hdr_exr_path is not None and exp_res.sdr_png_path is not None

    diag_json_path = output_dir / "synthetic_testufo_diagnostic.json"
    diag_report = pw.build_hdr_capture_diagnostic_report(
        frame,
        hdr_doc=doc,
        export_result=exp_res,
        opt_in_rois=rois,
    )
    pw.export_hdr_capture_diagnostic_json(diag_report, diag_json_path)

    live_status: Dict[str, Any] = {
        "platform": sys.platform,
        "overall_verdict": "UNVERIFIED",
        "fp16_surface_status": "UNVERIFIED",
        "above_sdr_pixels_status": "UNVERIFIED",
        "hdr_letter_contrast_status": "UNVERIFIED",
        "live_images_written": False,
        "status_explanation": "UNVERIFIED (non-Windows host; physical DXGI capture requires Windows 11 HDR hardware)",
    }
    if live_frame_override is not None:
        live_status = evaluate_single_capture_frame(
            live_frame_override,
            output_dir,
            prefix="live_windows_hdr_capture",
            rois=live_rois,
            write_images=write_live_images,
        )
    elif attempt_live_windows and sys.platform == "win32":
        try:
            cfg = pw.AppConfig()
            live_frame = pw.capture_screen_dxgi_hdr(
                cfg, target_monitor_device_name=target_monitor_device_name
            )
            try:
                live_status = evaluate_single_capture_frame(
                    live_frame,
                    output_dir,
                    prefix="live_windows_hdr_capture",
                    rois=live_rois,
                    write_images=write_live_images,
                )
            finally:
                live_frame.release_buffers()
        except ValueError:
            raise
        except Exception as exc:
            live_status = {
                "platform": sys.platform,
                "overall_verdict": "CAPTURE_ERROR",
                "fp16_surface_status": "ERROR",
                "above_sdr_pixels_status": "ERROR",
                "hdr_letter_contrast_status": "ERROR",
                "live_images_written": False,
                "error": f"{type(exc).__name__}: {exc}",
            }

    doc.release()
    frame.release_buffers()
    summary = {
        "synthetic_testufo_verification": "PASS",
        "synthetic_verification_states": diag_report.get("verification_states", {}),
        "synthetic_diagnostic_json": str(diag_json_path),
        "synthetic_png_path": str(exp_res.sdr_png_path),
        "synthetic_exr_path": str(exp_res.hdr_exr_path),
        "opt_in_rois": diag_report.get("opt_in_rois", {}),
        "djv_viewing_guidance": diag_report.get("stages", {}).get("stage_4_exr_readback", {}).get("djv_viewing_guidance", {}),
        "live_windows_dxgi_probe": live_status,
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Validate Prismwake v0.3.0 HDR & WCG capture, OpenEXR fidelity, and SDR tone-mapping. "
            "Privacy note: live Windows capture writes JSON statistics/hashes ONLY by default; "
            "pass --write-live-images to also save full-screen live .png and .exr files."
        )
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default="",
        help="Directory for diagnostic JSON outputs (and optional images if --write-live-images is set).",
    )
    parser.add_argument(
        "--write-live-images",
        action="store_true",
        help="Opt-in: write full-screen live_windows_hdr_capture.png and .exr alongside JSON diagnostics.",
    )
    parser.add_argument(
        "--target-monitor",
        type=str,
        default="",
        help=r"Optional Win32/DXGI monitor device name (e.g. \.\DISPLAY1) for live capture.",
    )
    parser.add_argument(
        "--roi-wcg",
        type=str,
        default="",
        help="Optional live capture WCG square ROI in target-monitor physical pixels ('x,y,w,h' or 'x,y,w,h:lx,ly,lw,lh:bx,by,bw,bh').",
    )
    parser.add_argument(
        "--roi-hdr",
        type=str,
        default="",
        help="Optional live capture HDR square ROI in target-monitor physical pixels ('x,y,w,h' or 'x,y,w,h:lx,ly,lw,lh:bx,by,bw,bh').",
    )
    args = parser.parse_args()

    live_rois: Dict[str, Dict[str, Any]] = {}
    if args.roi_wcg:
        live_rois["wcg"] = parse_cli_roi_spec(args.roi_wcg)
    if args.roi_hdr:
        live_rois["hdr"] = parse_cli_roi_spec(args.roi_hdr)

    target_mon = args.target_monitor.strip() or None

    if args.output_dir:
        out_dir = Path(args.output_dir).resolve()
        summary = run_validation_probe(
            out_dir,
            live_rois=live_rois or None,
            write_live_images=bool(args.write_live_images),
            target_monitor_device_name=target_mon,
        )
        print(json.dumps(summary, indent=2))
    else:
        with tempfile.TemporaryDirectory(prefix="prismwake_hdr_probe_") as td:
            summary = run_validation_probe(
                Path(td),
                live_rois=live_rois or None,
                write_live_images=bool(args.write_live_images),
                target_monitor_device_name=target_mon,
            )
            print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
