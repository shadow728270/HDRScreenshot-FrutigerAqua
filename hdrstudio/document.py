"""
Prismwake v0.3.0 (`HDR Studio`) — Non-Destructive HDR Capture Document Model (`hdrstudio.document`)
====================================================================================================
Defines the immutable, cropped HDR source buffer (`HdrSourceBuffer`), coordinate/monitor metadata
(`HdrCropMetadata`), non-destructive tone-mapping parameters (`ToneMapParameters`), export variant
records (`ExportVariantRecord`), and the top-level `HdrCaptureDocument`.

Key Ownership & Lifetime Guarantees:
  1. `HdrSourceBuffer` owns ONLY the cropped selection slice `(crop_h, crop_w, 3)` in `float16`
     or `float32` linear scRGB, marked read-only (`writeable = False`) with SHA-256 verification.
  2. Extracting a cropped `HdrCaptureDocument` from `CapturedFrame` before `SnipOverlayWindow`
     closes allows the 50 MB full-screen 4K `CapturedFrame.raw_scrgb_float` array to be freed
     immediately without losing the selected region's HDR pixels.
  3. `sdr_preview_cache` is stored in a separate slot and can be invalidated or regenerated at
     any time without touching `hdr_source`.
  4. `capture_default_tone_map_params` preserves the initial capture parameters so the user can
     always perform a one-click `reset_tone_map_to_capture_defaults()` in HDR Studio.
  5. `HdrCaptureDocument.release()` deterministically releases the cropped HDR buffer and preview
     cache when an export or Studio session completes.
"""

from __future__ import annotations

import base64
import copy
import zlib

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import math
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .color_science import (
    DEFAULT_SDR_WHITE_NITS,
    DEFAULT_SDR_WHITE_SCALE,
    HdrLuminanceStats,
    HdrSanitizationReport,
    HdrValidationError,
    MAX_SDR_WHITE_NITS,
    MIN_SDR_WHITE_NITS,
    REC709_D65_CHROMATICITIES,
    SCRGB_COLOR_SPACE_ID,
    SCRGB_NOMINAL_UNIT_NITS,
    SdrSourceCannotExportHdrError,
    VALID_TONE_MAP_MODES,
    compute_hdr_dynamic_range_stats,
    sanitize_scrgb_buffer,
    tone_map_scrgb_to_srgb,
    validate_genuine_hdr_source,
)


HDR_DOCUMENT_SCHEMA_VERSION: int = 1

ALLOWED_ANNOTATION_MASK_DTYPES = frozenset(
    {"uint8", "bool", "int8", "int16", "uint16", "int32", "uint32", "float16", "float32", "float64"}
)


def encode_json_safe_bytes(val: Any) -> Dict[str, Any]:
    """
    Encodes raw `bytes` (such as `AnnotationItem.compressed_mask`) into a versioned,
    JSON-serializable dictionary (`{"__prismwake_bytes__": "base64_v1", "b64": ..., "byte_len": ...}`).
    """
    if val is None or val == b"" or val == "":
        return {"__prismwake_bytes__": "base64_v1", "b64": "", "byte_len": 0}
    if isinstance(val, Mapping) and val.get("__prismwake_bytes__") == "base64_v1":
        raw_b = decode_json_safe_bytes(val)
        return {
            "__prismwake_bytes__": "base64_v1",
            "b64": base64.b64encode(raw_b).decode("ascii"),
            "byte_len": len(raw_b),
        }
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw_b = bytes(val)
        return {
            "__prismwake_bytes__": "base64_v1",
            "b64": base64.b64encode(raw_b).decode("ascii"),
            "byte_len": len(raw_b),
        }
    if isinstance(val, str):
        raw_b = base64.b64decode(val.encode("ascii"), validate=True)
        return {
            "__prismwake_bytes__": "base64_v1",
            "b64": base64.b64encode(raw_b).decode("ascii"),
            "byte_len": len(raw_b),
        }
    raise ValueError(f"Unsupported bytes payload for JSON serialization: {type(val)!r}")


def decode_json_safe_bytes(val: Any) -> bytes:
    """
    Decodes a versioned `base64_v1` dictionary (or legacy raw `bytes`) back into `bytes`,
    validating base64 alphabet and `byte_len`.
    """
    if val is None or val == b"" or val == "":
        return b""
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val)
    if isinstance(val, Mapping):
        tag = val.get("__prismwake_bytes__")
        if tag != "base64_v1":
            raise ValueError(f"Unsupported bytes encoding marker: {tag!r}")
        b64_str = val.get("b64", "")
        if not isinstance(b64_str, str):
            raise ValueError("Encoded bytes 'b64' field must be a string.")
        raw_b = base64.b64decode(b64_str.encode("ascii"), validate=True) if b64_str else b""
        exp_len = val.get("byte_len")
        if exp_len is not None:
            if isinstance(exp_len, bool) or not isinstance(exp_len, int) or exp_len < 0:
                raise ValueError(f"Invalid byte_len in encoded bytes: {exp_len!r}")
            if len(raw_b) != exp_len:
                raise ValueError(f"Decoded bytes length ({len(raw_b)}) != expected byte_len ({exp_len}).")
        return raw_b
    if isinstance(val, str):
        return base64.b64decode(val.encode("ascii"), validate=True)
    raise ValueError(f"Cannot decode bytes from {type(val)!r}")


def encode_json_safe_ndarray(arr: Any) -> Optional[Dict[str, Any]]:
    """
    Encodes a NumPy `ndarray` mask into a versioned, JSON-serializable dictionary
    (`{"__prismwake_ndarray__": "ndarray_v1", "dtype": ..., "shape": [...], "compression": "zlib_b64", "b64": ..., "byte_len": ...}`).
    """
    if arr is None:
        return None
    if isinstance(arr, Mapping) and arr.get("__prismwake_ndarray__") == "ndarray_v1":
        arr = decode_json_safe_ndarray(arr)
    if not isinstance(arr, np.ndarray):
        raise ValueError(f"Expected numpy.ndarray or None for mask, got {type(arr)!r}")
    c_arr = np.ascontiguousarray(arr)
    dt_name = str(c_arr.dtype)
    if dt_name not in ALLOWED_ANNOTATION_MASK_DTYPES:
        raise ValueError(f"Unsupported ndarray dtype for serialization: {dt_name!r}")
    if c_arr.ndim < 1 or c_arr.ndim > 3 or any(int(d) <= 0 or int(d) > 16384 for d in c_arr.shape):
        raise ValueError(f"Invalid ndarray mask shape: {c_arr.shape!r}")
    raw_b = c_arr.tobytes()
    comp_b = zlib.compress(raw_b, level=1)
    return {
        "__prismwake_ndarray__": "ndarray_v1",
        "dtype": dt_name,
        "shape": [int(d) for d in c_arr.shape],
        "compression": "zlib_b64",
        "b64": base64.b64encode(comp_b).decode("ascii"),
        "byte_len": len(raw_b),
    }


def decode_json_safe_ndarray(val: Any) -> Optional[np.ndarray]:
    """
    Decodes a versioned `ndarray_v1` dictionary (or existing `np.ndarray`) into a validated
    NumPy array, verifying `dtype`, `shape`, `byte_len`, base64, and zlib payload integrity.
    """
    if val is None:
        return None
    if isinstance(val, np.ndarray):
        if str(val.dtype) not in ALLOWED_ANNOTATION_MASK_DTYPES:
            raise ValueError(f"Disallowed ndarray mask dtype: {val.dtype}")
        if val.ndim < 1 or val.ndim > 3 or any(int(d) <= 0 or int(d) > 16384 for d in val.shape):
            raise ValueError(f"Invalid ndarray mask shape: {val.shape!r}")
        return np.array(val, copy=True)
    if not isinstance(val, Mapping):
        raise ValueError(f"Malformed serialized ndarray mask: expected dict, got {type(val)!r}")
    tag = val.get("__prismwake_ndarray__")
    if tag != "ndarray_v1":
        raise ValueError(f"Unsupported ndarray encoding marker: {tag!r}")
    dt_str = str(val.get("dtype", ""))
    if dt_str not in ALLOWED_ANNOTATION_MASK_DTYPES:
        raise ValueError(f"Disallowed ndarray dtype in mask payload: {dt_str!r}")
    dt = np.dtype(dt_str)
    raw_shape = val.get("shape")
    if not isinstance(raw_shape, (list, tuple)) or not (1 <= len(raw_shape) <= 3):
        raise ValueError(f"Invalid shape in mask payload: {raw_shape!r}")
    shape: List[int] = []
    for dim in raw_shape:
        if isinstance(dim, bool) or not isinstance(dim, int) or dim <= 0 or dim > 16384:
            raise ValueError(f"Invalid dimension {dim!r} in mask shape {raw_shape!r}")
        shape.append(int(dim))
    expected_nbytes = int(np.prod(shape)) * int(dt.itemsize)
    rec_byte_len = val.get("byte_len")
    if rec_byte_len is not None:
        if isinstance(rec_byte_len, bool) or not isinstance(rec_byte_len, int) or rec_byte_len != expected_nbytes:
            raise ValueError(
                f"Mask byte_len ({rec_byte_len!r}) does not match dtype*shape ({expected_nbytes} bytes)."
            )
    b64_str = val.get("b64", "")
    if not isinstance(b64_str, str) or not b64_str:
        raise ValueError("Mask payload is missing 'b64' string.")
    comp_bytes = base64.b64decode(b64_str.encode("ascii"), validate=True)
    comp_mode = str(val.get("compression", "zlib_b64"))
    if comp_mode == "zlib_b64":
        raw_bytes = zlib.decompress(comp_bytes)
    elif comp_mode in ("none", "raw_b64"):
        raw_bytes = comp_bytes
    else:
        raise ValueError(f"Unsupported mask compression mode: {comp_mode!r}")
    if len(raw_bytes) != expected_nbytes:
        raise ValueError(
            f"Decompressed mask byte length ({len(raw_bytes)}) != expected ({expected_nbytes})."
        )
    return np.frombuffer(raw_bytes, dtype=dt).reshape(tuple(shape)).copy()


def serialize_single_annotation_item(it: Any) -> Dict[str, Any]:
    """
    Canonical JSON-safe serializer for a single annotation item (accepting either a `Mapping`
    or an `AnnotationItem` / `_RestoredAnnotationItem` object). Preserves all 18 supported
    properties (`tool`, `color`, `thickness`, `points`, `text`, `font_size`, `opacity`,
    `tolerance`, `callout_number`, `callout_radius`, `outline_color`, `blur_radius`,
    `pixel_size`, `shape_mode`, `fill_bbox`, `logical_bbox`, `compressed_mask`, `mask`)
    with explicit JSON-safe encodings for `bytes` and `np.ndarray`.
    """
    is_map = isinstance(it, Mapping)

    def _get(key: str, default: Any = None) -> Any:
        if is_map:
            v = it.get(key, default)
            return default if v is None else v
        v = getattr(it, key, default)
        return default if v is None else v

    tool_str = str(_get("tool", "pen") or "pen")
    raw_col = _get("color", "#00E5FF")
    if hasattr(raw_col, "name") and callable(raw_col.name):
        col_str = str(raw_col.name())
    else:
        col_str = str(raw_col or "#00E5FF")

    raw_pts = _get("points", []) or []
    pts_list: List[List[float]] = []
    for p in raw_pts:
        if hasattr(p, "x") and hasattr(p, "y"):
            px = float(p.x()) if callable(p.x) else float(p.x)
            py = float(p.y()) if callable(p.y) else float(p.y)
            pts_list.append([px, py])
        elif isinstance(p, (tuple, list)) and len(p) >= 2:
            pts_list.append([float(p[0]), float(p[1])])

    raw_sm = _get("shape_mode", None)
    if raw_sm is None or str(raw_sm).strip() == "":
        shape_mode_str = "brush" if tool_str.strip().lower().endswith("_brush") else "rect"
    else:
        shape_mode_str = str(raw_sm).strip().lower()
        if tool_str.strip().lower().endswith("_brush") and shape_mode_str == "rect":
            shape_mode_str = "brush"

    raw_pix = _get("pixel_size", _get("pixelate_size", 12))
    default_callout_no = 1 if tool_str.strip().lower() == "callout" else 0
    raw_callout_no = _get("callout_number", default_callout_no)

    raw_fb = _get("fill_bbox", None)
    fill_bbox_list: Optional[List[int]] = None
    if isinstance(raw_fb, (list, tuple)) and len(raw_fb) == 4:
        fill_bbox_list = [int(raw_fb[0]), int(raw_fb[1]), int(raw_fb[2]), int(raw_fb[3])]

    raw_lb = _get("logical_bbox", None)
    logical_bbox_list: Optional[List[float]] = None
    if isinstance(raw_lb, (list, tuple)) and len(raw_lb) == 4:
        logical_bbox_list = [float(raw_lb[0]), float(raw_lb[1]), float(raw_lb[2]), float(raw_lb[3])]

    raw_cm = _get("compressed_mask", b"")
    encoded_cm = encode_json_safe_bytes(raw_cm)

    raw_mask = _get("mask", None)
    encoded_mask = encode_json_safe_ndarray(raw_mask)

    out: Dict[str, Any] = {
        "tool": tool_str,
        "color": col_str,
        "thickness": int(_get("thickness", 3)),
        "points": pts_list,
        "text": str(_get("text", "")),
        "font_size": int(_get("font_size", 16)),
        "opacity": int(_get("opacity", 100)),
        "tolerance": int(_get("tolerance", 32)),
        "callout_number": int(raw_callout_no),
        "callout_radius": int(_get("callout_radius", 14)),
        "outline_color": str(_get("outline_color", "#FFFFFF")),
        "blur_radius": int(_get("blur_radius", 12)),
        "pixel_size": int(raw_pix),
        "shape_mode": shape_mode_str,
        "fill_bbox": fill_bbox_list,
        "logical_bbox": logical_bbox_list,
        "compressed_mask": encoded_cm,
        "mask": encoded_mask,
    }
    if is_map:
        for k, v in it.items():
            if k in out or str(k).startswith("_"):
                continue
            if isinstance(v, (bytes, bytearray, memoryview)):
                out[str(k)] = encode_json_safe_bytes(v)
            elif isinstance(v, np.ndarray):
                out[str(k)] = encode_json_safe_ndarray(v)
            elif isinstance(v, (str, int, float, bool, list, dict)) or v is None:
                out[str(k)] = copy.deepcopy(v)
    return out


# DXGI_MODE_ROTATION codes (1=Identity/0°, 2=Rotate90, 3=Rotate180, 4=Rotate270)
DXGI_ROTATION_TO_DEGREES: Dict[int, int] = {
    0: 0,
    1: 0,
    2: 90,
    3: 180,
    4: 270,
    90: 90,
    180: 180,
    270: 270,
}


def generate_hdr_capture_id(now_utc: Optional[datetime] = None) -> str:
    """Generates a stable, unique capture identifier (`pw_hdr_YYYYMMDD_HHMMSS_mmm_<6hex>`)."""
    dt = now_utc or datetime.now(timezone.utc)
    stamp = dt.strftime("%Y%m%d_%H%M%S_%f")[:-3]
    token = secrets.token_hex(3)
    return f"pw_hdr_{stamp}_{token}"


def normalize_rotation_degrees(rotation_value: int) -> int:
    """Normalizes a DXGI rotation enum (`1..4`) or degree angle (`0, 90, 180, 270`) to degrees."""
    val = int(rotation_value)
    if val in DXGI_ROTATION_TO_DEGREES:
        return DXGI_ROTATION_TO_DEGREES[val]
    return (val % 360 + 360) % 360


def compute_exact_crop_bounds(
    selection_local_rect: Optional[Tuple[float, float, float, float]],
    *,
    overlay_width: int,
    overlay_height: int,
    image_width: int,
    image_height: int,
    rotation_degrees: int = 0,
) -> Tuple[int, int, int, int]:
    """
    Converts an overlay widget-local logical selection `(left, top, width, height)` into exact,
    clamped physical framebuffer pixel bounds `(crop_x, crop_y, crop_w, crop_h)` inside
    `[0, image_width] x [0, image_height]`.

    Handles:
      - Non-integer DPI scaling (e.g. 125%, 150%, 175%) where `image_width / overlay_width` is fractional.
      - Dragging in any direction (negative width/height normalized cleanly).
      - Display rotation (`0`, `90`, `180`, `270` degrees or DXGI codes `1..4`) when logical coordinates
        are oriented prior to framebuffer rotation.
      - Full-frame selection when `selection_local_rect` is `None`.
    """
    iw = max(1, int(image_width))
    ih = max(1, int(image_height))
    ow = max(1, int(overlay_width))
    oh = max(1, int(overlay_height))

    if selection_local_rect is None:
        return (0, 0, iw, ih)

    lx, ly, lw, lh = selection_local_rect
    x0_f = min(float(lx), float(lx) + float(lw))
    x1_f = max(float(lx), float(lx) + float(lw))
    y0_f = min(float(ly), float(ly) + float(lh))
    y1_f = max(float(ly), float(ly) + float(lh))

    rot = normalize_rotation_degrees(rotation_degrees)
    if rot == 90:
        u0, u1 = x0_f / float(ow), x1_f / float(ow)
        v0, v1 = y0_f / float(oh), y1_f / float(oh)
        rx0, rx1 = 1.0 - v1, 1.0 - v0
        ry0, ry1 = u0, u1
        px0 = int(round(rx0 * float(iw)))
        px1 = int(round(rx1 * float(iw)))
        py0 = int(round(ry0 * float(ih)))
        py1 = int(round(ry1 * float(ih)))
    elif rot == 180:
        u0, u1 = x0_f / float(ow), x1_f / float(ow)
        v0, v1 = y0_f / float(oh), y1_f / float(oh)
        px0 = int(round((1.0 - u1) * float(iw)))
        px1 = int(round((1.0 - u0) * float(iw)))
        py0 = int(round((1.0 - v1) * float(ih)))
        py1 = int(round((1.0 - v0) * float(ih)))
    elif rot == 270:
        u0, u1 = x0_f / float(ow), x1_f / float(ow)
        v0, v1 = y0_f / float(oh), y1_f / float(oh)
        rx0, rx1 = v0, v1
        ry0, ry1 = 1.0 - u1, 1.0 - u0
        px0 = int(round(rx0 * float(iw)))
        px1 = int(round(rx1 * float(iw)))
        py0 = int(round(ry0 * float(ih)))
        py1 = int(round(ry1 * float(ih)))
    else:
        scale_x = float(iw) / float(ow)
        scale_y = float(ih) / float(oh)
        px0 = int(round(x0_f * scale_x))
        py0 = int(round(y0_f * scale_y))
        px1 = int(round(x1_f * scale_x))
        py1 = int(round(y1_f * scale_y))

    px0 = max(0, min(iw - 1, px0))
    py0 = max(0, min(ih - 1, py0))
    px1 = max(px0 + 1, min(iw, px1))
    py1 = max(py0 + 1, min(ih, py1))
    return (px0, py0, px1 - px0, py1 - py0)


@dataclass(frozen=True)
class HdrCropMetadata:
    """
    Exact physical and logical coordinate provenance for a cropped capture, including
    multi-monitor virtual-desktop origin (which may be negative), DPI scale, and rotation.
    """
    crop_x: int
    crop_y: int
    crop_width: int
    crop_height: int
    source_full_width: int
    source_full_height: int
    virtual_desktop_rect: Tuple[int, int, int, int] = (0, 0, 1920, 1080)
    monitor_device_name: str = ""
    monitor_hmonitor: int = 0
    adapter_description: str = ""
    monitor_dpi_scale: float = 1.0
    qt_device_pixel_ratio: float = 1.0
    rotation_degrees: int = 0

    @property
    def global_physical_crop_rect(self) -> Tuple[int, int, int, int]:
        """
        Returns the cropped region's global physical desktop coordinates
        `(global_phys_x, global_phys_y, crop_width, crop_height)`, preserving negative
        monitor origins when the captured monitor is left of or above the primary display.
        """
        mon_x, mon_y, _mon_w, _mon_h = self.virtual_desktop_rect
        return (
            int(mon_x) + int(self.crop_x),
            int(mon_y) + int(self.crop_y),
            int(self.crop_width),
            int(self.crop_height),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "crop_x": int(self.crop_x),
            "crop_y": int(self.crop_y),
            "crop_width": int(self.crop_width),
            "crop_height": int(self.crop_height),
            "source_full_width": int(self.source_full_width),
            "source_full_height": int(self.source_full_height),
            "virtual_desktop_rect": [int(v) for v in self.virtual_desktop_rect],
            "global_physical_crop_rect": [int(v) for v in self.global_physical_crop_rect],
            "monitor_device_name": str(self.monitor_device_name),
            "monitor_hmonitor": int(self.monitor_hmonitor),
            "adapter_description": str(self.adapter_description),
            "monitor_dpi_scale": round(float(self.monitor_dpi_scale), 4),
            "qt_device_pixel_ratio": round(float(self.qt_device_pixel_ratio), 4),
            "rotation_degrees": int(self.rotation_degrees),
        }


def _safe_float(val: Any, default: float, lo: float, hi: float, *, strict: bool = False) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        if strict:
            raise HdrValidationError(f"Expected numeric parameter value, got {val!r}.")
        return float(default)
    f = float(val)
    if not math.isfinite(f):
        if strict:
            raise HdrValidationError(f"Non-finite numeric parameter value: {val!r}.")
        return float(default)
    return float(max(lo, min(hi, f)))


@dataclass(frozen=True)
class ToneMapParameters:
    """
    Independent, versioned non-destructive tone-mapping parameters for HDR Studio (Prompt 1 & 2):
      - `white_scale`: SDR paper-white scale in scRGB units (`1.0 == 80 nits`, `2.5 == 200 nits`).
      - `mode`: Tone-mapping operator (`sdr_exact_knee`, `reinhard_luma`, `aces_filmic`, `bt2390_eetf`).
      - `knee_start`: Highlight knee start (`0.50` to `0.98`).
      - `max_headroom`: Target HDR headroom ratio (`1.2` to `25.0`).
      - `exposure_ev`: Exposure adjustment in EV stops (`-6.0` to `+6.0`).
      - `highlights`: Highlight roll-off / compression (`-100.0` to `+100.0`).
      - `shadows`: Shadow lift / recovery (`-100.0` to `+100.0`).
      - `contrast`: Linear contrast around 0.18 mid-grey (`0.50` to `2.00`).
      - `midtone_balance`: Midtone separation balance (`-100.0` to `+100.0`).
      - `saturation`: Luminance-preserving chroma scale (`0.00` to `2.00`).
      - `highlight_desaturation`: Smooth highlight roll-off desaturation (`0.00` to `1.00`).
    """
    schema_version: int = 1
    white_scale: float = DEFAULT_SDR_WHITE_SCALE
    mode: str = "sdr_exact_knee"
    knee_start: float = 0.80
    max_headroom: float = 6.0
    match_display_peak: bool = False
    auto_hdr_gamma22_fix: bool = False
    boost_sdr_whites: bool = False
    exposure_ev: float = 0.0
    contrast: float = 1.0
    midtone_balance: float = 0.0
    saturation: float = 1.0
    highlight_desaturation: float = 0.0
    highlights: float = 0.0
    shadows: float = 0.0

    @property
    def sdr_white_nits(self) -> float:
        return float(self.white_scale) * SCRGB_NOMINAL_UNIT_NITS

    @property
    def target_peak_nits(self) -> float:
        return float(self.white_scale) * float(self.max_headroom) * SCRGB_NOMINAL_UNIT_NITS

    def clamped(self) -> "ToneMapParameters":
        """Returns a sanitized `ToneMapParameters` with all numeric fields clamped to valid ranges."""
        norm_mode = str(self.mode or "sdr_exact_knee").strip().lower()
        if norm_mode not in VALID_TONE_MAP_MODES:
            norm_mode = "sdr_exact_knee"
        return ToneMapParameters(
            schema_version=int(self.schema_version) if isinstance(self.schema_version, int) else 1,
            white_scale=_safe_float(
                self.white_scale,
                DEFAULT_SDR_WHITE_SCALE,
                MIN_SDR_WHITE_NITS / SCRGB_NOMINAL_UNIT_NITS,
                MAX_SDR_WHITE_NITS / SCRGB_NOMINAL_UNIT_NITS,
            ),
            mode=norm_mode,
            knee_start=_safe_float(self.knee_start, 0.80, 0.50, 0.98),
            max_headroom=_safe_float(self.max_headroom, 6.0, 1.20, 25.0),
            match_display_peak=bool(self.match_display_peak),
            auto_hdr_gamma22_fix=bool(self.auto_hdr_gamma22_fix),
            boost_sdr_whites=bool(self.boost_sdr_whites),
            exposure_ev=_safe_float(self.exposure_ev, 0.0, -6.0, 6.0),
            contrast=_safe_float(self.contrast, 1.0, 0.50, 2.00),
            midtone_balance=_safe_float(self.midtone_balance, 0.0, -100.0, 100.0),
            saturation=_safe_float(self.saturation, 1.0, 0.00, 2.00),
            highlight_desaturation=_safe_float(self.highlight_desaturation, 0.0, 0.00, 1.00),
            highlights=_safe_float(self.highlights, 0.0, -100.0, 100.0),
            shadows=_safe_float(self.shadows, 0.0, -100.0, 100.0),
        )

    def with_white_scale(self, new_white_scale: float) -> "ToneMapParameters":
        return replace(self, white_scale=max(0.5, float(new_white_scale))).clamped()

    def with_sdr_white_nits(self, sdr_white_nits: float) -> "ToneMapParameters":
        clamped_nits = max(MIN_SDR_WHITE_NITS, min(MAX_SDR_WHITE_NITS, float(sdr_white_nits)))
        return replace(self, white_scale=clamped_nits / SCRGB_NOMINAL_UNIT_NITS).clamped()

    def with_changes(self, **kwargs: Any) -> "ToneMapParameters":
        if "sdr_white_nits" in kwargs:
            nits = float(kwargs.pop("sdr_white_nits"))
            kwargs["white_scale"] = max(MIN_SDR_WHITE_NITS, min(MAX_SDR_WHITE_NITS, nits)) / SCRGB_NOMINAL_UNIT_NITS
        return replace(self, **kwargs).clamped()

    def diff(self, other: "ToneMapParameters") -> Dict[str, Tuple[Any, Any]]:
        """
        Computes a dictionary of parameters that differ between `self` (A) and `other` (B),
        mapping `field_name -> (val_a, val_b)`. Includes `sdr_white_nits` when `white_scale` differs.
        """
        diffs: Dict[str, Tuple[Any, Any]] = {}
        for k, va in self.to_dict().items():
            if k == "schema_version":
                continue
            vb = getattr(other, k)
            if isinstance(va, float) and isinstance(vb, float):
                if abs(va - vb) > 1e-4:
                    diffs[k] = (round(va, 4), round(vb, 4))
            elif va != vb:
                diffs[k] = (va, vb)
        if "white_scale" in diffs:
            diffs["sdr_white_nits"] = (round(self.sdr_white_nits, 1), round(other.sdr_white_nits, 1))
        return diffs

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["sdr_white_nits"] = round(self.sdr_white_nits, 2)
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, strict: bool = False) -> "ToneMapParameters":
        if not isinstance(data, Mapping):
            raise HdrValidationError(f"Expected a mapping for ToneMapParameters, got {type(data).__name__}.")
        ws = data.get("white_scale", None)
        if ws is None and "sdr_white_nits" in data:
            nits = _safe_float(
                data["sdr_white_nits"],
                DEFAULT_SDR_WHITE_NITS,
                MIN_SDR_WHITE_NITS,
                MAX_SDR_WHITE_NITS,
                strict=strict,
            )
            ws = nits / SCRGB_NOMINAL_UNIT_NITS
        else:
            ws = _safe_float(
                ws if ws is not None else DEFAULT_SDR_WHITE_SCALE,
                DEFAULT_SDR_WHITE_SCALE,
                MIN_SDR_WHITE_NITS / SCRGB_NOMINAL_UNIT_NITS,
                MAX_SDR_WHITE_NITS / SCRGB_NOMINAL_UNIT_NITS,
                strict=strict,
            )

        raw_mode = data.get("mode", "sdr_exact_knee")
        if not isinstance(raw_mode, str):
            if strict:
                raise HdrValidationError(f"Invalid mode type: {raw_mode!r}")
            norm_mode = "sdr_exact_knee"
        else:
            norm_mode = raw_mode.strip().lower()
            if norm_mode not in VALID_TONE_MAP_MODES:
                if strict:
                    raise HdrValidationError(
                        f"Unsupported tone-mapping mode {raw_mode!r}; expected one of {VALID_TONE_MAP_MODES}."
                    )
                norm_mode = "sdr_exact_knee"

        return cls(
            schema_version=1,
            white_scale=ws,
            mode=norm_mode,
            knee_start=_safe_float(data.get("knee_start", 0.80), 0.80, 0.50, 0.98, strict=strict),
            max_headroom=_safe_float(data.get("max_headroom", 6.0), 6.0, 1.20, 25.0, strict=strict),
            match_display_peak=bool(data.get("match_display_peak", False)),
            auto_hdr_gamma22_fix=bool(data.get("auto_hdr_gamma22_fix", False)),
            boost_sdr_whites=bool(data.get("boost_sdr_whites", False)),
            exposure_ev=_safe_float(data.get("exposure_ev", 0.0), 0.0, -6.0, 6.0, strict=strict),
            contrast=_safe_float(data.get("contrast", 1.0), 1.0, 0.50, 2.00, strict=strict),
            midtone_balance=_safe_float(data.get("midtone_balance", 0.0), 0.0, -100.0, 100.0, strict=strict),
            saturation=_safe_float(data.get("saturation", 1.0), 1.0, 0.00, 2.00, strict=strict),
            highlight_desaturation=_safe_float(
                data.get("highlight_desaturation", 0.0), 0.0, 0.00, 1.00, strict=strict
            ),
            highlights=_safe_float(data.get("highlights", 0.0), 0.0, -100.0, 100.0, strict=strict),
            shadows=_safe_float(data.get("shadows", 0.0), 0.0, -100.0, 100.0, strict=strict),
        )


@dataclass(frozen=True)
class ExportVariantRecord:
    """Metadata and cryptographic checksum for an exported file variant (`.png`, `.exr`, `.jxr`)."""
    variant_role: str          # "sdr_png", "hdr_exr", "hdr_jxr"
    file_path: str
    format_name: str           # "PNG", "EXR", "JXR"
    width: int
    height: int
    pixel_precision: str       # "uint8", "float16", "float32"
    file_size_bytes: int
    sha256_hex: str
    created_at_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class HdrSourceBuffer:
    """
    Immutable, thread-safe owner of cropped linear-scRGB floating-point pixels `(H, W, 3)`.
    Enforces read-only NumPy view semantics (`flags.writeable = False`) so downstream
    tone-mapping or preview code can never mutate the original HDR source in-place.
    """

    def __init__(
        self,
        scrgb_pixels: np.ndarray,
        *,
        is_hdr_surface: bool = True,
        preserve_wide_gamut_negatives: bool = True,
        target_dtype: Any = None,
    ) -> None:
        valid = validate_genuine_hdr_source(scrgb_pixels, is_hdr_surface=is_hdr_surface)
        dtype_to_use = (
            np.dtype(target_dtype)
            if target_dtype is not None
            else (np.float16 if valid.dtype == np.float16 else np.float32)
        )
        sanitized, report = sanitize_scrgb_buffer(
            valid,
            preserve_wide_gamut_negatives=preserve_wide_gamut_negatives,
            target_dtype=dtype_to_use,
        )
        sanitized.flags.writeable = False
        self._lock = threading.RLock()
        self._pixels: Optional[np.ndarray] = sanitized
        self._sanitization_report: HdrSanitizationReport = report
        self._height: int = int(sanitized.shape[0])
        self._width: int = int(sanitized.shape[1])
        self._dtype_str: str = str(sanitized.dtype)
        self._nbytes: int = int(sanitized.nbytes)
        self._sha256_hex: str = hashlib.sha256(sanitized.tobytes()).hexdigest()
        self._released: bool = False

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    @property
    def shape(self) -> Tuple[int, int, int]:
        return (self._height, self._width, 3)

    @property
    def dtype_str(self) -> str:
        return self._dtype_str

    @property
    def allocated_bytes(self) -> int:
        with self._lock:
            return 0 if self._released or self._pixels is None else int(self._pixels.nbytes)

    @property
    def sha256_hex(self) -> str:
        return self._sha256_hex

    @property
    def sanitization_report(self) -> HdrSanitizationReport:
        return self._sanitization_report

    @property
    def is_released(self) -> bool:
        with self._lock:
            return self._released

    @property
    def scrgb_float(self) -> np.ndarray:
        return self.pixels_readonly

    @property
    def pixels_readonly(self) -> np.ndarray:
        """Returns a read-only NumPy view of the cropped linear-scRGB buffer."""
        with self._lock:
            if self._released or self._pixels is None:
                raise RuntimeError("HdrSourceBuffer has already been released.")
            view = self._pixels.view()
            view.flags.writeable = False
            return view

    def snapshot_copy(self, dtype: Any = None) -> np.ndarray:
        """Returns a writable copy of the cropped linear-scRGB buffer for worker/export processing."""
        with self._lock:
            if self._released or self._pixels is None:
                raise RuntimeError("HdrSourceBuffer has already been released.")
            target_dt = self._pixels.dtype if dtype is None else np.dtype(dtype)
            return np.array(self._pixels, dtype=target_dt, copy=True)

    def verify_integrity(self) -> bool:
        """Verifies that the immutable buffer contents still match the creation SHA-256."""
        with self._lock:
            if self._released or self._pixels is None:
                return False
            current_sha = hashlib.sha256(self._pixels.tobytes()).hexdigest()
            return current_sha == self._sha256_hex

    def clone(self, *, copy_pixels: bool = False) -> "HdrSourceBuffer":
        """
        Creates an independent `HdrSourceBuffer` handle with its own release lifecycle.
        Because `self._pixels` is strictly immutable (`flags.writeable == False`), sharing
        a read-only NumPy view (`copy_pixels=False`) avoids duplicating 50 MB at 4K on the
        GUI thread while remaining 100% isolated from `self.release()` (which only sets
        `self._pixels = None` on the original handle). When `copy_pixels=True` or
        `self._pixels.flags.writeable` is True, allocates a fresh read-only array copy.
        """
        with self._lock:
            if self._released or self._pixels is None:
                raise RuntimeError("Cannot clone a released HdrSourceBuffer.")
            if copy_pixels or self._pixels.flags.writeable:
                cloned_px = np.array(self._pixels, dtype=self._pixels.dtype, copy=True)
            else:
                cloned_px = self._pixels.view()
            cloned_px.flags.writeable = False
            inst = object.__new__(HdrSourceBuffer)
            inst._lock = threading.RLock()
            inst._pixels = cloned_px
            inst._sanitization_report = self._sanitization_report
            inst._height = self._height
            inst._width = self._width
            inst._dtype_str = self._dtype_str
            inst._nbytes = self._nbytes
            inst._sha256_hex = self._sha256_hex
            inst._released = False
            return inst

    def release_hdr_source(self) -> int:
        return self.release()

    def release(self) -> int:
        """Deterministically releases the underlying NumPy floating-point array (idempotent)."""
        with self._lock:
            if self._released or self._pixels is None:
                return 0
            freed = int(self._pixels.nbytes)
            self._pixels = None
            self._released = True
            return freed


class HdrCaptureDocument:
    """
    Versioned, non-destructive HDR capture document representing a cropped capture region,
    its immutable linear-scRGB floating-point source, coordinate/monitor metadata,
    independent tone-mapping parameters, structured annotation snapshot, and separate
    8-bit SDR preview cache.
    """

    def __init__(
        self,
        *,
        capture_id: Optional[str] = None,
        is_genuine_hdr: bool,
        crop_metadata: HdrCropMetadata,
        tone_map_params: ToneMapParameters,
        hdr_source: Optional[HdrSourceBuffer] = None,
        sdr_preview_cache: Optional[np.ndarray] = None,
        annotations_snapshot: Optional[Sequence[Dict[str, Any]]] = None,
        annotation_reference_white_nits: Optional[float] = None,
        monitor_profile_snapshot: Optional[Dict[str, Any]] = None,
        created_at_utc: Optional[str] = None,
        schema_version: int = HDR_DOCUMENT_SCHEMA_VERSION,
    ) -> None:
        if is_genuine_hdr and hdr_source is None:
            raise SdrSourceCannotExportHdrError(
                "HdrCaptureDocument marked is_genuine_hdr=True must have a valid HdrSourceBuffer."
            )
        if not is_genuine_hdr and hdr_source is not None:
            raise HdrValidationError(
                "HdrCaptureDocument marked is_genuine_hdr=False cannot hold an HdrSourceBuffer."
            )

        self._lock = threading.RLock()
        self.capture_id: str = str(capture_id or generate_hdr_capture_id())
        self.created_at_utc: str = str(
            created_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        self.schema_version: int = int(schema_version)
        self.is_genuine_hdr: bool = bool(is_genuine_hdr)
        self.color_space: str = SCRGB_COLOR_SPACE_ID if is_genuine_hdr else "srgb_uint8"
        self.nominal_unit_nits: float = SCRGB_NOMINAL_UNIT_NITS
        self.chromaticities: Tuple[float, ...] = REC709_D65_CHROMATICITIES
        self.crop_metadata: HdrCropMetadata = crop_metadata
        clamped_params = tone_map_params.clamped()
        self.tone_map_params: ToneMapParameters = clamped_params
        self.capture_default_tone_map_params: ToneMapParameters = clamped_params
        self.detected_white_scale: float = float(clamped_params.white_scale)
        self.annotation_reference_white_nits: float = float(
            annotation_reference_white_nits
            if annotation_reference_white_nits is not None
            else clamped_params.sdr_white_nits
        )
        self.monitor_profile_snapshot: Dict[str, Any] = copy.deepcopy(dict(monitor_profile_snapshot or {}))
        self._hdr_source: Optional[HdrSourceBuffer] = hdr_source
        self._sdr_preview_cache: Optional[np.ndarray] = (
            np.ascontiguousarray(sdr_preview_cache, dtype=np.uint8)
            if sdr_preview_cache is not None
            else None
        )
        self.annotations_snapshot: List[Dict[str, Any]] = cls_ser if (cls_ser := HdrCaptureDocument.serialize_annotations_snapshot(annotations_snapshot)) else []
        self.export_variants: List[ExportVariantRecord] = []
        self._luminance_stats: Optional[HdrLuminanceStats] = None

    @property
    def hdr_source(self) -> Optional[HdrSourceBuffer]:
        with self._lock:
            return self._hdr_source

    @property
    def linear_rgb(self) -> Optional[np.ndarray]:
        """Returns the immutable read-only linear-scRGB float array `(H, W, 3)` when available."""
        with self._lock:
            if self._hdr_source is None or self._hdr_source.is_released:
                return None
            return self._hdr_source.pixels_readonly

    @property
    def sdr_preview_cache(self) -> Optional[np.ndarray]:
        with self._lock:
            return self._sdr_preview_cache

    @property
    def luminance_stats(self) -> Optional[HdrLuminanceStats]:
        with self._lock:
            if (
                self._luminance_stats is None
                and self._hdr_source is not None
                and not self._hdr_source.is_released
            ):
                self._luminance_stats = compute_hdr_dynamic_range_stats(
                    self._hdr_source.pixels_readonly,
                    white_scale=self.tone_map_params.white_scale,
                )
            return self._luminance_stats

    @property
    def can_export_genuine_hdr(self) -> bool:
        with self._lock:
            return bool(
                self.is_genuine_hdr
                and self._hdr_source is not None
                and not self._hdr_source.is_released
            )

    @property
    def has_measured_hdr_headroom(self) -> bool:
        """
        Returns True only when the captured float buffer contains actual measured pixel values
        exceeding the SDR reference white level (`white_scale * 1.001`).
        Distinguishes a true HDR scene from an FP16 desktop container holding SDR-clamped content.
        """
        with self._lock:
            stats = self.luminance_stats
            if not self.can_export_genuine_hdr or stats is None:
                return False
            return bool(
                stats.has_values_above_sdr_white
                and stats.headroom_ratio_vs_sdr_white > 1.01
            )

    @property
    def hdr_headroom_warning(self) -> str:
        """
        Returns an actionable diagnostic warning when an FP16 surface (`is_genuine_hdr=True`)
        carries zero measured HDR headroom above SDR reference white (`headroom_ratio_vs_sdr_white <= 1.01`),
        or when the capture is an 8-bit SDR fallback.
        """
        with self._lock:
            if not self.is_genuine_hdr:
                return (
                    "8-bit SDR capture surface: Windows HDR / Advanced Color was not active on this display "
                    "or native DXGI FP16 capture was bypassed."
                )
            if self.luminance_stats is None:
                return ""
            if not self.has_measured_hdr_headroom:
                return (
                    f"FP16 scRGB container captured, but 0 pixels in this region exceed SDR reference white "
                    f"({self._luminance_stats.sdr_white_nits:.0f} nits; measured peak={self._luminance_stats.peak_channel_nits:.0f} nits, "
                    f"headroom={self._luminance_stats.headroom_ratio_vs_sdr_white:.2f}x). "
                    "The browser or application may have rendered SDR-clamped content instead of HDR."
                )
            return "" 

    @property
    def allocated_bytes(self) -> int:
        with self._lock:
            total = 0
            if self._hdr_source is not None:
                total += self._hdr_source.allocated_bytes
            if self._sdr_preview_cache is not None:
                total += int(self._sdr_preview_cache.nbytes)
            return total

    def update_tone_map_parameters(
        self,
        new_params: ToneMapParameters,
        *,
        tone_mapper: Optional[Callable[..., np.ndarray]] = None,
        regenerate_preview: bool = False,
    ) -> Optional[np.ndarray]:
        """
        Updates the non-destructive `ToneMapParameters` without modifying `_hdr_source`.
        Invalidates (or regenerates when `tone_mapper` is provided or `regenerate_preview=True`)
        `_sdr_preview_cache`.
        """
        with self._lock:
            clamped = new_params.clamped()
            prev_ws = float(self.tone_map_params.white_scale)
            self.tone_map_params = clamped
            self._sdr_preview_cache = None
            if abs(prev_ws - float(clamped.white_scale)) > 1e-6:
                self._luminance_stats = None
            if self._hdr_source is not None and not self._hdr_source.is_released:
                if tone_mapper is not None:
                    try:
                        rgb = tone_mapper(
                            self._hdr_source.pixels_readonly,
                            params=clamped,
                        )
                    except TypeError:
                        rgb = tone_mapper(
                            self._hdr_source.pixels_readonly,
                            white_scale=clamped.white_scale,
                            mode=clamped.mode,
                            knee_start=clamped.knee_start,
                            max_headroom=clamped.max_headroom,
                            auto_hdr_gamma22_fix=clamped.auto_hdr_gamma22_fix,
                            boost_sdr_whites=clamped.boost_sdr_whites,
                        )
                    self._sdr_preview_cache = np.ascontiguousarray(rgb, dtype=np.uint8)
                elif regenerate_preview:
                    rgb = tone_map_scrgb_to_srgb(
                        self._hdr_source.pixels_readonly,
                        params=clamped,
                    )
                    self._sdr_preview_cache = np.ascontiguousarray(rgb, dtype=np.uint8)
            return self._sdr_preview_cache

    def reset_tone_map_to_capture_defaults(
        self,
        *,
        regenerate_preview: bool = True,
    ) -> ToneMapParameters:
        """
        Resets `self.tone_map_params` back to the initial `capture_default_tone_map_params`
        recorded at capture time without modifying `hdr_source`.
        """
        with self._lock:
            self.update_tone_map_parameters(
                self.capture_default_tone_map_params,
                regenerate_preview=regenerate_preview,
            )
            return self.tone_map_params

    def render_sdr_preview(
        self,
        params: Optional[ToneMapParameters] = None,
        *,
        update_cache: bool = True,
    ) -> np.ndarray:
        """
        Renders an 8-bit sRGB `uint8` array `(H, W, 3)` from the non-destructive `hdr_source`
        using `params` (or `self.tone_map_params`). Falls back to `sdr_preview_cache` when
        the document is SDR-only.
        """
        with self._lock:
            eff_params = (params or self.tone_map_params).clamped()
            if self._hdr_source is not None and not self._hdr_source.is_released:
                srgb = tone_map_scrgb_to_srgb(
                    self._hdr_source.pixels_readonly,
                    params=eff_params,
                )
                if update_cache and params is None:
                    self._sdr_preview_cache = srgb
                return srgb
            if self._sdr_preview_cache is not None:
                return np.array(self._sdr_preview_cache, dtype=np.uint8, copy=True)
            raise SdrSourceCannotExportHdrError(
                "Cannot render HDR tone-mapped preview: document has no active HDR source or SDR cache."
            )

    def set_sdr_preview_cache(self, sdr_rgb: Optional[np.ndarray]) -> None:
        """Stores or replaces the 8-bit SDR preview cache independently of the HDR source."""
        with self._lock:
            if sdr_rgb is None:
                self._sdr_preview_cache = None
            else:
                self._sdr_preview_cache = np.ascontiguousarray(sdr_rgb[:, :, :3], dtype=np.uint8)

    def record_export_variant(self, variant: ExportVariantRecord) -> None:
        with self._lock:
            self.export_variants.append(variant)

    def release_sdr_preview_cache(self) -> int:
        with self._lock:
            if self._sdr_preview_cache is None:
                return 0
            freed = int(self._sdr_preview_cache.nbytes)
            self._sdr_preview_cache = None
            return freed

    def clone_for_export_snapshot(
        self,
        *,
        active_params: Optional[ToneMapParameters] = None,
        annotation_white_nits: Optional[float] = None,
        clone_sdr_cache: Optional[bool] = None,
        copy_hdr_pixels: bool = False,
    ) -> "HdrCaptureDocument":
        """
        Creates a completely independent, thread-safe `HdrCaptureDocument` snapshot in O(1) time
        without recomputing full-frame luminance percentiles on the GUI thread.
        Owns an isolated `HdrSourceBuffer` handle and a deep-copied `annotations_snapshot`.
        Subsequent mutations, redactions, or `release()` calls on `self` have zero effect
        on the returned snapshot document.
        """
        with self._lock:
            eff_p = (active_params if active_params is not None else self.tone_map_params).clamped()
            eff_nits = float(
                annotation_white_nits
                if annotation_white_nits is not None
                else self.annotation_reference_white_nits
            )
            has_hdr = self._hdr_source is not None and not self._hdr_source.is_released
            cloned_src = (
                self._hdr_source.clone(copy_pixels=copy_hdr_pixels)
                if has_hdr
                else None
            )
            do_sdr_copy = (not has_hdr) if clone_sdr_cache is None else bool(clone_sdr_cache)
            cloned_sdr = (
                np.array(self._sdr_preview_cache, dtype=np.uint8, copy=True)
                if (do_sdr_copy and self._sdr_preview_cache is not None)
                else None
            )
            cloned_doc = object.__new__(HdrCaptureDocument)
            cloned_doc._lock = threading.RLock()
            cloned_doc.capture_id = self.capture_id
            cloned_doc.created_at_utc = self.created_at_utc
            cloned_doc.schema_version = self.schema_version
            cloned_doc.is_genuine_hdr = self.is_genuine_hdr
            cloned_doc.color_space = self.color_space
            cloned_doc.nominal_unit_nits = self.nominal_unit_nits
            cloned_doc.chromaticities = self.chromaticities
            cloned_doc.crop_metadata = copy.deepcopy(self.crop_metadata)
            cloned_doc.tone_map_params = eff_p
            cloned_doc.capture_default_tone_map_params = self.capture_default_tone_map_params
            cloned_doc.detected_white_scale = self.detected_white_scale
            cloned_doc.annotation_reference_white_nits = eff_nits
            cloned_doc.monitor_profile_snapshot = copy.deepcopy(self.monitor_profile_snapshot)
            cloned_doc._hdr_source = cloned_src
            cloned_doc._sdr_preview_cache = cloned_sdr
            cloned_doc.annotations_snapshot = (
                HdrCaptureDocument.serialize_annotations_snapshot(self.annotations_snapshot)
                if self.annotations_snapshot
                else []
            )
            cloned_doc.export_variants = []
            cloned_doc._luminance_stats = self._luminance_stats
            return cloned_doc

    def release(self) -> int:
        """
        Deterministically releases both the cropped `HdrSourceBuffer` and `sdr_preview_cache`.
        Safe to call multiple times (idempotent).
        """
        with self._lock:
            freed = 0
            if self._hdr_source is not None:
                freed += self._hdr_source.release()
            if self._sdr_preview_cache is not None:
                freed += int(self._sdr_preview_cache.nbytes)
                self._sdr_preview_cache = None
            return freed

    def to_metadata_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "schema_version": self.schema_version,
                "capture_id": self.capture_id,
                "created_at_utc": self.created_at_utc,
                "is_genuine_hdr": self.is_genuine_hdr,
                "color_space": self.color_space,
                "nominal_unit_nits": self.nominal_unit_nits,
                "chromaticities": list(self.chromaticities),
                "detected_white_scale": round(self.detected_white_scale, 4),
                "sdr_white_nits": round(self.tone_map_params.sdr_white_nits, 2),
                "annotation_reference_white_nits": round(self.annotation_reference_white_nits, 2),
                "crop_metadata": self.crop_metadata.to_dict(),
                "tone_map_params": self.tone_map_params.to_dict(),
                "capture_default_tone_map_params": self.capture_default_tone_map_params.to_dict(),
                "monitor_profile_snapshot": dict(self.monitor_profile_snapshot),
                "hdr_source_sha256": self._hdr_source.sha256_hex if self._hdr_source else None,
                "hdr_source_dtype": self._hdr_source.dtype_str if self._hdr_source else None,
                "hdr_source_released": self._hdr_source.is_released if self._hdr_source else True,
                "luminance_stats": self._luminance_stats.to_dict() if self._luminance_stats else None,
                "annotation_count": len(self.annotations_snapshot),
                "export_variants": [v.to_dict() for v in self.export_variants],
            }

    @staticmethod
    def serialize_annotations_snapshot(
        annotations: Optional[Sequence[Any]],
    ) -> List[Dict[str, Any]]:
        """
        Produces a canonical, deep-copied, JSON-safe list of annotation dictionaries capturing
        every supported attribute (`tool`, `color`, `thickness`, `points`, `opacity`, `tolerance`,
        `text`, `font_size`, `callout_number`, `callout_radius`, `outline_color`, `blur_radius`,
        `pixel_size`, `shape_mode`, `fill_bbox`, `logical_bbox`, `compressed_mask`, `mask`).
        """
        if not annotations:
            return []
        return [serialize_single_annotation_item(it) for it in annotations]

    @classmethod
    def from_captured_frame(
        cls,
        frame: Any,
        *,
        crop_rect_px: Optional[Tuple[int, int, int, int]] = None,
        tone_map_params: Optional[ToneMapParameters] = None,
        annotations: Optional[Sequence[Any]] = None,
        annotation_reference_white_nits: Optional[float] = None,
        monitor_profile_snapshot: Optional[Dict[str, Any]] = None,
        qt_dpr: float = 1.0,
        rotation_degrees: int = 0,
        require_hdr: bool = False,
        target_dtype: Any = None,
    ) -> "HdrCaptureDocument":
        """
        Extracts a cropped `HdrCaptureDocument` from a `CapturedFrame` BEFORE `frame.release_buffers()`
        is called:
          - Slices ONLY `[crop_y : crop_y + crop_h, crop_x : crop_x + crop_w, :3]` from `frame.raw_scrgb_float`
            so the full-screen 4K buffer is never retained on the document.
          - When the frame is SDR-only (`not frame.is_hdr_surface or frame.raw_scrgb_float is None`),
            raises `SdrSourceCannotExportHdrError` if `require_hdr=True`, or creates an SDR-only
            document (`is_genuine_hdr=False`, `hdr_source=None`) if `require_hdr=False`.
        """
        raw_hdr = getattr(frame, "raw_scrgb_float", None)
        is_hdr = bool(getattr(frame, "is_hdr_surface", False) and raw_hdr is not None)

        if require_hdr and not is_hdr:
            raise SdrSourceCannotExportHdrError(
                "Capture does not contain genuine floating-point HDR data (is_hdr_surface=False or raw_scrgb_float=None)."
            )

        if is_hdr and isinstance(raw_hdr, np.ndarray):
            full_h, full_w = int(raw_hdr.shape[0]), int(raw_hdr.shape[1])
        else:
            srgb_arr = getattr(frame, "srgb_image", None)
            if isinstance(srgb_arr, np.ndarray) and srgb_arr.ndim >= 2:
                full_h, full_w = int(srgb_arr.shape[0]), int(srgb_arr.shape[1])
            else:
                full_w = int(getattr(frame, "full_width", 1920))
                full_h = int(getattr(frame, "full_height", 1080))

        if crop_rect_px is not None:
            cx, cy, cw, ch = crop_rect_px
            cx = max(0, min(full_w - 1, int(cx)))
            cy = max(0, min(full_h - 1, int(cy)))
            cw = max(1, min(full_w - cx, int(cw)))
            ch = max(1, min(full_h - cy, int(ch)))
        else:
            cx, cy, cw, ch = 0, 0, full_w, full_h

        vrect = tuple(getattr(frame, "virtual_rect", (0, 0, full_w, full_h)))
        if len(vrect) != 4:
            vrect = (0, 0, full_w, full_h)

        crop_meta = HdrCropMetadata(
            crop_x=cx,
            crop_y=cy,
            crop_width=cw,
            crop_height=ch,
            source_full_width=full_w,
            source_full_height=full_h,
            virtual_desktop_rect=(int(vrect[0]), int(vrect[1]), int(vrect[2]), int(vrect[3])),
            monitor_device_name=str(
                getattr(frame, "win32_device_name", "") or getattr(frame, "display_device", "")
            ),
            monitor_hmonitor=int(getattr(frame, "hmonitor", 0) or 0),
            adapter_description=str(getattr(frame, "adapter_description", "") or ""),
            monitor_dpi_scale=float(getattr(frame, "monitor_dpi_scale", 1.0) or 1.0),
            qt_device_pixel_ratio=float(qt_dpr or 1.0),
            rotation_degrees=normalize_rotation_degrees(rotation_degrees),
        )

        det_ws = float(getattr(frame, "detected_white_scale", DEFAULT_SDR_WHITE_SCALE) or DEFAULT_SDR_WHITE_SCALE)
        eff_params = tone_map_params or ToneMapParameters(white_scale=det_ws)

        hdr_buf: Optional[HdrSourceBuffer] = None
        if is_hdr and isinstance(raw_hdr, np.ndarray):
            cropped_slice = raw_hdr[cy : cy + ch, cx : cx + cw, :3]
            hdr_buf = HdrSourceBuffer(
                cropped_slice,
                is_hdr_surface=True,
                preserve_wide_gamut_negatives=True,
                target_dtype=target_dtype,
            )

        sdr_crop: Optional[np.ndarray] = None
        srgb_img = getattr(frame, "srgb_image", None)
        if (
            isinstance(srgb_img, np.ndarray)
            and srgb_img.ndim == 3
            and not getattr(frame, "is_preview", False)
            and srgb_img.shape[0] == full_h
            and srgb_img.shape[1] == full_w
        ):
            sdr_crop = np.ascontiguousarray(srgb_img[cy : cy + ch, cx : cx + cw, :3].copy(), dtype=np.uint8)

        ann_snap = cls.serialize_annotations_snapshot(annotations)

        return cls(
            is_genuine_hdr=is_hdr,
            crop_metadata=crop_meta,
            tone_map_params=eff_params,
            hdr_source=hdr_buf,
            sdr_preview_cache=sdr_crop,
            annotations_snapshot=ann_snap,
            annotation_reference_white_nits=annotation_reference_white_nits,
            monitor_profile_snapshot=monitor_profile_snapshot,
        )
