"""
Prismwake v0.3.0 (`HDR Studio`) — HDR-Aware Linear-scRGB Annotation Compositor (`hdrstudio.hdr_compositor`)
===========================================================================================================
Composites capture annotations (`pen`, `line`, `arrow`, `rect`, `ellipse`, `callout`, `text`, `fill`,
`blur`, `pixelate`, `redact`) directly in **linear-scRGB float32 space** (`1.0 == 80.0 nits`) without
flattening untouched HDR background pixels to 8-bit SDR:
  - Configurable Annotation Reference White Luminance (`annotation_white_nits`, default = capture's
    `sdr_white_nits`, e.g. `200.0` or `203.0` nits = `2.5375` scRGB, adjustable across `80..2000` nits):
      * Annotation colors (`#RRGGBB`) are converted from sRGB to linear Rec.709 `[0, 1]` and scaled
        by `annotation_white_scale = annotation_white_nits / 80.0`.
      * Ensures vector strokes, callouts, and text labels look crisp and naturally balanced against
        bright HDR content without appearing dim (`80` nits) or blown out (`10,000` nits).
  - Zero-Drift Guarantee for Untouched HDR Pixels:
      * Blending is restricted strictly to pixels where the rasterized annotation coverage mask
        has `alpha > 0` (or inside filter region boxes / brush stroke masks).
      * Every unannotated pixel in the exported `.exr` / `.jxr` buffer retains its exact original
        floating-point value bit-for-bit.
  - Linear-Light Region Filters (`redact`, `blur`, `pixelate`) in both Rectangular (`shape_mode="rect"`)
    and Freehand Brush (`shape_mode="brush"`, `*_brush`) modes:
      * `redact`: Irreversibly scrubs the target region or brush mask in-place with solid linear-scRGB
        color (`#000000` -> `0.0, 0.0, 0.0`), leaving zero recoverable HDR detail inside the stroke
        while preserving pixels outside the brush mask bit-for-bit.
      * `blur`: Separable linear-light box/Gaussian blur directly on float32 scRGB channels, masked
        strictly to the brush stroke when `shape_mode="brush"`.
      * `pixelate`: World-grid-aligned block averaging directly on float32 scRGB channels, masked
        strictly to the brush stroke when `shape_mode="brush"`.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
import zlib

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .color_science import (
    DEFAULT_SDR_WHITE_NITS,
    DEFAULT_SDR_WHITE_SCALE,
    SCRGB_NOMINAL_UNIT_NITS,
    apply_permanent_redaction_scrgb,
    hex_color_to_linear_scrgb,
    srgb_channel_to_linear,
)
from .document import ALLOWED_ANNOTATION_MASK_DTYPES, decode_json_safe_bytes, decode_json_safe_ndarray


MIN_ANNOTATION_WHITE_NITS: float = 80.0
MAX_ANNOTATION_WHITE_NITS: float = 2000.0


def clamp_annotation_white_nits(
    nits: Optional[float],
    *,
    default_nits: float = DEFAULT_SDR_WHITE_NITS,
) -> float:
    if nits is None or not isinstance(nits, (int, float)) or not math.isfinite(float(nits)):
        return float(max(MIN_ANNOTATION_WHITE_NITS, min(MAX_ANNOTATION_WHITE_NITS, default_nits)))
    return float(max(MIN_ANNOTATION_WHITE_NITS, min(MAX_ANNOTATION_WHITE_NITS, float(nits))))


def _extract_ann_field(ann: Any, name: str, default: Any) -> Any:
    if isinstance(ann, Mapping):
        val = ann.get(name, default)
        return default if val is None else val
    val = getattr(ann, name, default)
    return default if val is None else val


def normalize_annotation_tool_and_mode(ann: Any) -> Tuple[str, str]:
    """
    Normalizes an annotation's `tool` and `shape_mode` into `(family, mode)`:
      - `family` in `("redact", "blur", "pixelate", "callout", "fill", "rect", ...)`
      - `mode` is `"brush"` or `"rect"` for `redact`/`blur`/`pixelate`, `"point"` for `callout`,
        else `"default"`.
    """
    raw_tool = str(_extract_ann_field(ann, "tool", "pen") or "pen").strip().lower()
    raw_sm = str(_extract_ann_field(ann, "shape_mode", "rect") or "rect").strip().lower()
    if raw_tool in ("redact", "redact_rect", "redact_brush"):
        mode = "brush" if (raw_tool == "redact_brush" or raw_sm == "brush") else "rect"
        return ("redact", mode)
    if raw_tool in ("blur", "blur_rect", "blur_brush"):
        mode = "brush" if (raw_tool == "blur_brush" or raw_sm == "brush") else "rect"
        return ("blur", mode)
    if raw_tool in ("pixelate", "pixelate_rect", "pixelate_brush"):
        mode = "brush" if (raw_tool == "pixelate_brush" or raw_sm == "brush") else "rect"
        return ("pixelate", mode)
    if raw_tool == "rectangle":
        return ("rect", "default")
    if raw_tool == "callout":
        return ("callout", "point")
    return (raw_tool, "default")


def _to_crop_px_points(
    points: Sequence[Any],
    *,
    crop_x: float = 0.0,
    crop_y: float = 0.0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for pt in points:
        if hasattr(pt, "x") and hasattr(pt, "y"):
            px = float(pt.x()) if callable(pt.x) else float(pt.x)
            py = float(pt.y()) if callable(pt.y) else float(pt.y)
        else:
            px, py = float(pt[0]), float(pt[1])
        out.append(((px - crop_x) * scale_x, (py - crop_y) * scale_y))
    return out


def compute_filter_crop_bbox_and_mask(
    pts_crop: Sequence[Tuple[float, float]],
    cw: int,
    ch: int,
    *,
    mode: str = "rect",
    thickness: int = 3,
    scale_avg: float = 1.0,
    explicit_mask: Optional[np.ndarray] = None,
) -> Optional[Tuple[int, int, int, int, Optional[np.ndarray]]]:
    """
    Shared geometry helper computing the clipped integer bounding box `(ix0, iy0, ix1, iy1)` in
    crop-local coordinates `(0..cw, 0..ch)` and optional `(iy1 - iy0, ix1 - ix0)` `uint8` coverage
    mask (`0` or `255`) for `redact`, `blur`, and `pixelate` annotations:
      - Rejects non-finite (`NaN`/`Inf`) coordinates, off-canvas shapes, zero-width/zero-height
        rectangles, wrong-shape explicit masks, and all-zero explicit masks.
      - When `mode == "rect"` (and `explicit_mask is None`), requires `>= 2` points with non-zero
        width and height and returns `(ix0, iy0, ix1, iy1, None)` representing full rectangular
        coverage.
      - When `mode == "brush"`, supports single-point dabs (`len(pts_crop) == 1`) as well as
        horizontal, vertical, diagonal, and freehand multi-point paths, stamping circular caps
        and interpolated capsules of radius `rad` so every pixel along the stroke is covered
        while pixels outside the brush mask remain untouched.
    """
    if cw <= 0 or ch <= 0 or not pts_crop:
        return None
    for pt in pts_crop:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return None
        try:
            fx, fy = float(pt[0]), float(pt[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return None

    norm_mode = str(mode or "rect").strip().lower()
    if norm_mode != "brush":
        if len(pts_crop) < 2:
            return None
        p1, p2 = pts_crop[0], pts_crop[-1]
        x0_f, y0_f = float(p1[0]), float(p1[1])
        x1_f, y1_f = float(p2[0]), float(p2[1])
        if abs(x1_f - x0_f) <= 1e-6 or abs(y1_f - y0_f) <= 1e-6:
            return None
        rx0 = int(math.floor(min(x0_f, x1_f)))
        ry0 = int(math.floor(min(y0_f, y1_f)))
        rx1 = int(math.ceil(max(x0_f, x1_f)))
        ry1 = int(math.ceil(max(y0_f, y1_f)))
        ix0 = max(0, min(cw, rx0))
        iy0 = max(0, min(ch, ry0))
        ix1 = max(0, min(cw, rx1))
        iy1 = max(0, min(ch, ry1))
        if ix1 <= ix0 or iy1 <= iy0:
            return None
        if explicit_mask is not None:
            if (
                not isinstance(explicit_mask, np.ndarray)
                or explicit_mask.ndim != 2
                or str(explicit_mask.dtype) not in ALLOWED_ANNOTATION_MASK_DTYPES
            ):
                return None
            bh, bw = iy1 - iy0, ix1 - ix0
            if explicit_mask.shape != (bh, bw) or not bool(np.all(np.isfinite(explicit_mask))):
                return None
            m_u8 = np.where(explicit_mask > 0, np.uint8(255), np.uint8(0))
            if int(np.count_nonzero(m_u8)) <= 0:
                return None
            return (ix0, iy0, ix1, iy1, m_u8)
        return (ix0, iy0, ix1, iy1, None)

    th_clamped = max(1, min(64, int(thickness or 3)))
    eff_scale = max(0.25, float(scale_avg or 1.0))
    brush_diam = max(4, int(round(th_clamped * eff_scale)))
    rad = max(2, (brush_diam + 1) // 2)

    xs = [float(p[0]) for p in pts_crop]
    ys = [float(p[1]) for p in pts_crop]
    ix0 = max(0, min(cw, int(math.floor(min(xs) - rad - 2))))
    iy0 = max(0, min(ch, int(math.floor(min(ys) - rad - 2))))
    ix1 = max(0, min(cw, int(math.ceil(max(xs) + rad + 2))))
    iy1 = max(0, min(ch, int(math.ceil(max(ys) + rad + 2))))
    if ix1 <= ix0 or iy1 <= iy0:
        return None

    bw = ix1 - ix0
    bh = iy1 - iy0
    if explicit_mask is not None:
        if (
            not isinstance(explicit_mask, np.ndarray)
            or explicit_mask.ndim != 2
            or str(explicit_mask.dtype) not in ALLOWED_ANNOTATION_MASK_DTYPES
        ):
            return None
        if explicit_mask.shape != (bh, bw) or not bool(np.all(np.isfinite(explicit_mask))):
            return None
        mask_arr = np.where(explicit_mask > 0, np.uint8(255), np.uint8(0))
        if int(np.count_nonzero(mask_arr)) <= 0:
            return None
        return (ix0, iy0, ix1, iy1, mask_arr)

    mask_img = Image.new("L", (bw, bh), 0)
    mdraw = ImageDraw.Draw(mask_img)
    local_pts = [(float(px) - float(ix0), float(py) - float(iy0)) for px, py in pts_crop]

    if len(local_pts) == 1:
        px0, py0 = local_pts[0]
        mdraw.ellipse([px0 - rad, py0 - rad, px0 + rad, py0 + rad], fill=255)
    else:
        mdraw.line(local_pts, fill=255, width=brush_diam, joint="curve")
        step_dist = max(0.75, float(rad) * 0.35)
        for idx, (px0, py0) in enumerate(local_pts):
            mdraw.ellipse([px0 - rad, py0 - rad, px0 + rad, py0 + rad], fill=255)
            if idx + 1 < len(local_pts):
                px1, py1 = local_pts[idx + 1]
                seg_len = math.hypot(px1 - px0, py1 - py0)
                if seg_len > step_dist:
                    n_steps = max(2, int(math.ceil(seg_len / step_dist)))
                    for s_i in range(1, n_steps):
                        t = float(s_i) / float(n_steps)
                        sx_p = px0 + (px1 - px0) * t
                        sy_p = py0 + (py1 - py0) * t
                        mdraw.ellipse([sx_p - rad, sy_p - rad, sx_p + rad, sy_p + rad], fill=255)

    mask_arr = np.asarray(mask_img, dtype=np.uint8)
    mask_arr = np.where(mask_arr > 0, np.uint8(255), np.uint8(0))
    if int(np.count_nonzero(mask_arr)) <= 0:
        return None
    return (ix0, iy0, ix1, iy1, mask_arr)


def validate_permanent_redaction_annotations(
    annotations: Sequence[Any],
    width: int,
    height: int,
    *,
    crop_origin_xy: Tuple[float, float] = (0.0, 0.0),
    coord_scale_xy: Tuple[float, float] = (1.0, 1.0),
) -> List[Tuple[int, int, int, int, Optional[np.ndarray]]]:
    """
    Strictly validates every permanent-redaction annotation (`redact`, `redact_rect`, `redact_brush`)
    in `annotations` against target canvas dimensions `(width, height)` before any file or SQLite
    mutation occurs:
      - Rejects empty `points`, 1-point rectangular redactions, zero-width or zero-height rectangles,
        non-finite (`NaN`/`Inf`) coordinates, off-canvas shapes with zero in-bounds coverage,
        malformed `compressed_mask` or `mask` payloads, wrong-shape explicit masks, and all-zero
        coverage masks.
      - Permits valid single-point brush dabs (`redact_brush` / `shape_mode="brush"`) and valid
        redactions over already-black (`0.0`) pixels because validity is determined strictly by
        non-empty in-bounds mask coverage (`count_nonzero > 0`).
      - Raises `ValueError` with an actionable diagnostic message if any permanent redaction is invalid.
    """
    cw = int(width)
    ch = int(height)
    cx, cy = float(crop_origin_xy[0]), float(crop_origin_xy[1])
    sx, sy = float(coord_scale_xy[0]), float(coord_scale_xy[1])
    if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(sx) and math.isfinite(sy)) or sx <= 0.0 or sy <= 0.0:
        raise ValueError(
            f"Invalid redaction coordinate transform: origin=({cx}, {cy}), scale=({sx}, {sy})."
        )
    scale_avg = max(0.25, 0.5 * (sx + sy))

    validated_regions: List[Tuple[int, int, int, int, Optional[np.ndarray]]] = []
    for idx, item in enumerate(annotations or ()):
        tool, mode = normalize_annotation_tool_and_mode(item)
        if tool != "redact":
            continue
        if cw <= 0 or ch <= 0:
            raise ValueError(
                f"Permanent redaction #{idx} cannot be applied to invalid canvas dimensions ({cw}x{ch})."
            )

        raw_pts = _extract_ann_field(item, "points", None)
        if not isinstance(raw_pts, (list, tuple)) or len(raw_pts) == 0:
            raise ValueError(
                f"Permanent redaction #{idx} (mode={mode!r}) has empty or invalid 'points'."
            )
        if mode != "brush" and len(raw_pts) < 2:
            raise ValueError(
                f"Rectangular permanent redaction #{idx} requires at least 2 points; got {len(raw_pts)}."
            )

        parsed_pts: List[Tuple[float, float]] = []
        for p_i, pt in enumerate(raw_pts):
            try:
                if hasattr(pt, "x") and hasattr(pt, "y"):
                    px = float(pt.x()) if callable(pt.x) else float(pt.x)
                    py = float(pt.y()) if callable(pt.y) else float(pt.y)
                elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    px, py = float(pt[0]), float(pt[1])
                else:
                    raise ValueError(f"Point #{p_i} is not a 2-tuple")
            except Exception as exc:
                raise ValueError(
                    f"Permanent redaction #{idx} point #{p_i} is malformed: {exc}"
                ) from exc
            if not (math.isfinite(px) and math.isfinite(py)):
                raise ValueError(
                    f"Permanent redaction #{idx} point #{p_i} has non-finite coordinates ({px}, {py})."
                )
            parsed_pts.append(((px - cx) * sx, (py - cy) * sy))

        if mode != "brush":
            p0, p1 = parsed_pts[0], parsed_pts[-1]
            if abs(p1[0] - p0[0]) <= 1e-6 or abs(p1[1] - p0[1]) <= 1e-6:
                raise ValueError(
                    f"Rectangular permanent redaction #{idx} has zero width or height: {p0} -> {p1}."
                )

        raw_thickness = _extract_ann_field(item, "thickness", 3)
        try:
            thickness = int(raw_thickness if raw_thickness is not None else 3)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Permanent redaction #{idx} has invalid thickness: {raw_thickness!r}") from exc
        if thickness <= 0:
            raise ValueError(f"Permanent redaction #{idx} has non-positive thickness: {thickness}")

        # Validate optional compressed_mask if present
        raw_cm = _extract_ann_field(item, "compressed_mask", None)
        has_nonempty_cm = False
        if isinstance(raw_cm, (bytes, bytearray, memoryview)):
            has_nonempty_cm = len(raw_cm) > 0
        elif isinstance(raw_cm, dict):
            has_nonempty_cm = bool(int(raw_cm.get("byte_len", 0) or 0) > 0 or str(raw_cm.get("b64", "") or "").strip())
        elif isinstance(raw_cm, str):
            has_nonempty_cm = bool(raw_cm.strip())
        elif raw_cm is not None:
            raise ValueError(f"Permanent redaction #{idx} has unsupported compressed_mask type: {type(raw_cm)!r}")

        decomp_cm_bytes: Optional[bytes] = None
        if has_nonempty_cm:
            try:
                comp_bytes = decode_json_safe_bytes(raw_cm)
                decomp_cm_bytes = zlib.decompress(comp_bytes)
            except Exception as exc:
                raise ValueError(
                    f"Permanent redaction #{idx} has corrupted compressed_mask: {exc}"
                ) from exc
            if not decomp_cm_bytes:
                raise ValueError(f"Permanent redaction #{idx} compressed_mask decompressed to 0 bytes.")

        # Validate optional explicit ndarray mask if present (must be strictly 2D with supported dtype)
        explicit_mask: Optional[np.ndarray] = None
        raw_m = _extract_ann_field(item, "mask", None)
        if raw_m is not None:
            try:
                explicit_mask = decode_json_safe_ndarray(raw_m)
            except Exception as exc:
                raise ValueError(
                    f"Permanent redaction #{idx} has malformed 'mask' payload: {exc}"
                ) from exc
            if explicit_mask is None or not isinstance(explicit_mask, np.ndarray) or explicit_mask.ndim != 2:
                raise ValueError(
                    f"Permanent redaction #{idx} 'mask' must be a 2D numpy array "
                    f"(got {None if explicit_mask is None else f'ndim={explicit_mask.ndim}, shape={explicit_mask.shape}'})."
                )
            if str(explicit_mask.dtype) not in ALLOWED_ANNOTATION_MASK_DTYPES or not bool(np.all(np.isfinite(explicit_mask))):
                raise ValueError(
                    f"Permanent redaction #{idx} 'mask' has unsupported dtype ({explicit_mask.dtype}) or non-finite values."
                )

        box_res = compute_filter_crop_bbox_and_mask(
            parsed_pts,
            cw,
            ch,
            mode=mode,
            thickness=thickness,
            scale_avg=scale_avg,
            explicit_mask=explicit_mask,
        )
        if box_res is None:
            raise ValueError(
                f"Permanent redaction #{idx} (mode={mode!r}) produces zero in-bounds pixel coverage "
                f"on ({cw}x{ch}) canvas or has a mismatched/empty mask."
            )
        ix0, iy0, ix1, iy1, mask_arr = box_res
        bh, bw = iy1 - iy0, ix1 - ix0
        if bw <= 0 or bh <= 0:
            raise ValueError(
                f"Permanent redaction #{idx} clipped bounding box is empty: ({ix0}, {iy0}, {ix1}, {iy1})."
            )
        if decomp_cm_bytes is not None and explicit_mask is None:
            if len(decomp_cm_bytes) != bw * bh:
                raise ValueError(
                    f"Permanent redaction #{idx} compressed_mask byte length {len(decomp_cm_bytes)} "
                    f"does not match bounding box ({bw}x{bh} = {bw * bh})."
                )
            cm_arr = np.frombuffer(decomp_cm_bytes, dtype=np.uint8).reshape((bh, bw))
            if int(np.count_nonzero(cm_arr > 0)) <= 0:
                raise ValueError(f"Permanent redaction #{idx} compressed_mask has zero active pixels.")
            mask_arr = np.where(cm_arr > 0, np.uint8(255), np.uint8(0))

        if mask_arr is not None:
            if mask_arr.ndim != 2 or mask_arr.shape != (bh, bw):
                raise ValueError(
                    f"Permanent redaction #{idx} mask shape {mask_arr.shape} != expected 2D bbox {(bh, bw)}."
                )
            if int(np.count_nonzero(mask_arr > 0)) <= 0:
                raise ValueError(f"Permanent redaction #{idx} coverage mask has zero active pixels.")

        validated_regions.append((ix0, iy0, ix1, iy1, mask_arr))

    return validated_regions


def compute_redaction_annotation_fingerprint(ann: Any) -> str:
    """
    Computes a canonical SHA-256 fingerprint for a permanent-redaction annotation
    (`redact`, `redact_rect`, `redact_brush`) across both live `AnnotationItem` instances
    and serialized dict representations so already-baked frozen export redactions can be
    differenced accurately against live project redactions.
    """
    tool, mode = normalize_annotation_tool_and_mode(ann)
    raw_pts = _extract_ann_field(ann, "points", ()) or ()
    norm_pts: List[List[float]] = []
    for pt in raw_pts:
        try:
            if hasattr(pt, "x") and hasattr(pt, "y"):
                px = float(pt.x()) if callable(pt.x) else float(pt.x)
                py = float(pt.y()) if callable(pt.y) else float(pt.y)
            else:
                px, py = float(pt[0]), float(pt[1])
            norm_pts.append([round(px, 4), round(py, 4)])
        except Exception:
            continue

    color_str = str(_extract_ann_field(ann, "color", "#000000") or "#000000").strip().upper()
    thickness_val = max(1, int(_extract_ann_field(ann, "thickness", 3) or 3))
    opacity_val = int(_extract_ann_field(ann, "opacity", 100) or 100)

    mask_sha = ""
    raw_m = _extract_ann_field(ann, "mask", None)
    if raw_m is not None:
        try:
            m_arr = decode_json_safe_ndarray(raw_m)
            if isinstance(m_arr, np.ndarray):
                m_u8 = np.where(m_arr > 0, np.uint8(255), np.uint8(0))
                mask_sha = f"ndarray:{m_u8.shape}:{hashlib.sha256(m_u8.tobytes()).hexdigest()}"
        except Exception:
            mask_sha = "ndarray:invalid"

    cm_sha = ""
    raw_cm = _extract_ann_field(ann, "compressed_mask", None)
    if raw_cm:
        try:
            cm_bytes = decode_json_safe_bytes(raw_cm)
            if cm_bytes:
                cm_sha = hashlib.sha256(cm_bytes).hexdigest()
        except Exception:
            cm_sha = "cm:invalid"

    canonical_obj = {
        "tool": tool,
        "mode": mode,
        "color": color_str,
        "thickness": thickness_val,
        "opacity": opacity_val,
        "points": norm_pts,
        "mask_sha": mask_sha,
        "cm_sha": cm_sha,
    }
    raw_json = json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw_json.encode("utf-8")).hexdigest()


def compute_delta_redaction_annotations(
    frozen_annotations: Sequence[Any],
    live_annotations: Sequence[Any],
) -> List[Any]:
    """
    Returns the ordered list of permanent-redaction annotations present in `live_annotations`
    that are NOT already present in `frozen_annotations` (by canonical redaction fingerprint
    multiset difference).
    """
    frozen_counts: Counter[str] = Counter()
    for f_ann in frozen_annotations or ():
        if normalize_annotation_tool_and_mode(f_ann)[0] == "redact":
            frozen_counts[compute_redaction_annotation_fingerprint(f_ann)] += 1

    delta: List[Any] = []
    for l_ann in live_annotations or ():
        if normalize_annotation_tool_and_mode(l_ann)[0] == "redact":
            fp = compute_redaction_annotation_fingerprint(l_ann)
            if frozen_counts.get(fp, 0) > 0:
                frozen_counts[fp] -= 1
            else:
                delta.append(l_ann)
    return delta


def _apply_linear_box_blur_scrgb(
    dst_scrgb: np.ndarray,
    ix0: int,
    iy0: int,
    ix1: int,
    iy1: int,
    radius: int = 8,
    passes: int = 2,
    *,
    mask: Optional[np.ndarray] = None,
) -> None:
    """
    Applies a fast separable linear-light blur directly to `dst_scrgb[iy0:iy1, ix0:ix1]`
    in float32 precision so HDR highlights blur physically in linear light.
    When `mask` is provided (`(iy1 - iy0, ix1 - ix0)`), only pixels with `mask > 0` are
    modified; pixels outside `mask` remain bit-for-bit untouched.
    """
    sub = dst_scrgb[iy0:iy1, ix0:ix1]
    sh, sw = int(sub.shape[0]), int(sub.shape[1])
    if sh <= 0 or sw <= 0:
        return
    r = max(2, min(32, int(radius)))
    work = sub.astype(np.float32, copy=True)
    if sh > 1 or sw > 1:
        ksize = 2 * r + 1
        inv_k = np.float32(1.0 / float(ksize))

        for _ in range(max(1, int(passes))):
            if sw > 1:
                pad_h = np.pad(work, ((0, 0), (r, r), (0, 0)), mode="edge")
                cs_h = np.cumsum(pad_h, axis=1, dtype=np.float32)
                work[:, 0, :] = cs_h[:, ksize - 1, :] * inv_k
                work[:, 1:, :] = (cs_h[:, ksize : ksize - 1 + sw, :] - cs_h[:, : sw - 1, :]) * inv_k

            if sh > 1:
                pad_v = np.pad(work, ((r, r), (0, 0), (0, 0)), mode="edge")
                cs_v = np.cumsum(pad_v, axis=0, dtype=np.float32)
                work[0, :, :] = cs_v[ksize - 1, :, :] * inv_k
                work[1:, :, :] = (cs_v[ksize : ksize - 1 + sh, :, :] - cs_v[: sh - 1, :, :]) * inv_k

    blurred_cast = work.astype(dst_scrgb.dtype, copy=False)
    if mask is not None and mask.shape[:2] == (sh, sw):
        active = mask > 0
        sub[active] = blurred_cast[active]
    else:
        dst_scrgb[iy0:iy1, ix0:ix1] = blurred_cast


def _apply_linear_pixelate_scrgb(
    dst_scrgb: np.ndarray,
    ix0: int,
    iy0: int,
    ix1: int,
    iy1: int,
    *,
    block_size: int = 12,
    world_offset_x: int = 0,
    world_offset_y: int = 0,
    mask: Optional[np.ndarray] = None,
) -> None:
    """
    Applies world-grid-aligned mosaic block averaging directly on linear-scRGB float channels
    inside `dst_scrgb[iy0:iy1, ix0:ix1]`.
    When `mask` is provided (`(iy1 - iy0, ix1 - ix0)`), only pixels with `mask > 0` are
    modified; pixels outside `mask` remain bit-for-bit untouched.
    """
    sub = dst_scrgb[iy0:iy1, ix0:ix1]
    sh, sw = int(sub.shape[0]), int(sub.shape[1])
    if sh <= 0 or sw <= 0:
        return
    b = max(2, int(block_size))
    gx_start = ((ix0 + world_offset_x) // b) * b - world_offset_x
    gy_start = ((iy0 + world_offset_y) // b) * b - world_offset_y

    target_buf = sub.copy() if mask is not None else sub

    y = gy_start
    while y < iy1:
        by0 = max(iy0, y)
        by1 = min(iy1, y + b)
        if by1 > by0:
            x = gx_start
            while x < ix1:
                bx0 = max(ix0, x)
                bx1 = min(ix1, x + b)
                if bx1 > bx0:
                    cell = dst_scrgb[by0:by1, bx0:bx1].astype(np.float32)
                    mean_rgb = np.mean(cell, axis=(0, 1)).astype(dst_scrgb.dtype)
                    target_buf[(by0 - iy0) : (by1 - iy0), (bx0 - ix0) : (bx1 - ix0)] = mean_rgb
                x += b
        y += b

    if mask is not None and mask.shape[:2] == (sh, sw):
        active = mask > 0
        sub[active] = target_buf[active]


def _parse_hex_rgba_u8(color_hex: str, opacity_pct: int = 100) -> Tuple[int, int, int, int]:
    s = str(color_hex or "#00E5FF").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) < 6:
        r, g, b = 0, 229, 255
    else:
        try:
            r = int(s[0:2], 16)
            g = int(s[2:4], 16)
            b = int(s[4:6], 16)
        except ValueError:
            r, g, b = 0, 229, 255
    a = int(round(255.0 * max(0.0, min(100.0, float(opacity_pct))) / 100.0))
    return (r, g, b, a)


def _rasterize_vector_item_rgba(
    width: int,
    height: int,
    tool: str,
    pts: Sequence[Tuple[float, float]],
    *,
    color_hex: str,
    thickness: int,
    opacity_pct: int,
    text: str,
    callout_number: int,
    callout_radius: int = 14,
    outline_color_hex: str = "#FFFFFF",
) -> np.ndarray:
    """
    Rasterizes a single vector/shape/text annotation at 2x supersampled resolution and
    downsamples to `(height, width, 4)` (`uint8` RGBA) for smooth anti-aliased linear-scRGB
    compositing.
    """
    ss = 2 if max(width, height) <= 2560 else 1
    sw = max(1, width * ss)
    sh = max(1, height * ss)
    img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    rgba = _parse_hex_rgba_u8(color_hex, opacity_pct)
    stroke_w = max(1, int(round(max(1, thickness) * ss)))
    scaled_pts = [(p[0] * ss, p[1] * ss) for p in pts]

    if tool == "pen":
        if len(scaled_pts) == 1:
            x, y = scaled_pts[0]
            rad = max(1.0, stroke_w * 0.5)
            draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=rgba)
        elif len(scaled_pts) >= 2:
            draw.line(scaled_pts, fill=rgba, width=stroke_w, joint="curve")
            rad = max(0.5, stroke_w * 0.45)
            for x, y in (scaled_pts[0], scaled_pts[-1]):
                draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=rgba)

    elif tool == "line" and len(scaled_pts) >= 2:
        draw.line([scaled_pts[0], scaled_pts[-1]], fill=rgba, width=stroke_w)

    elif tool == "arrow" and len(scaled_pts) >= 2:
        (x0, y0), (x1, y1) = scaled_pts[0], scaled_pts[-1]
        draw.line([(x0, y0), (x1, y1)], fill=rgba, width=stroke_w)
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy)
        if length > 1e-3:
            head_len = max(10.0 * ss, stroke_w * 3.5)
            angle = math.atan2(dy, dx)
            spread = math.pi / 6.5
            ax1 = x1 - head_len * math.cos(angle - spread)
            ay1 = y1 - head_len * math.sin(angle - spread)
            ax2 = x1 - head_len * math.cos(angle + spread)
            ay2 = y1 - head_len * math.sin(angle + spread)
            draw.polygon([(x1, y1), (ax1, ay1), (ax2, ay2)], fill=rgba)

    elif tool == "rect" and len(scaled_pts) >= 2:
        (x0, y0), (x1, y1) = scaled_pts[0], scaled_pts[-1]
        bx0, bx1 = min(x0, x1), max(x0, x1)
        by0, by1 = min(y0, y1), max(y0, y1)
        draw.rectangle([bx0, by0, bx1, by1], outline=rgba, width=stroke_w)

    elif tool == "fill" and len(scaled_pts) >= 2:
        (x0, y0), (x1, y1) = scaled_pts[0], scaled_pts[-1]
        bx0, bx1 = min(x0, x1), max(x0, x1)
        by0, by1 = min(y0, y1), max(y0, y1)
        draw.rectangle([bx0, by0, bx1, by1], fill=rgba)

    elif tool == "ellipse" and len(scaled_pts) >= 2:
        (x0, y0), (x1, y1) = scaled_pts[0], scaled_pts[-1]
        bx0, bx1 = min(x0, x1), max(x0, x1)
        by0, by1 = min(y0, y1), max(y0, y1)
        draw.ellipse([bx0, by0, bx1, by1], outline=rgba, width=stroke_w)

    elif tool == "callout" and len(scaled_pts) >= 1:
        cx, cy = scaled_pts[0]
        if len(scaled_pts) >= 2:
            tx, ty = scaled_pts[-1]
            draw.line([(cx, cy), (tx, ty)], fill=rgba, width=stroke_w)
        rad = max(int(max(8, callout_radius)) * ss, stroke_w * 2)
        out_r, out_g, out_b, _ = _parse_hex_rgba_u8(outline_color_hex or "#FFFFFF", opacity_pct)
        draw.ellipse(
            [cx - rad, cy - rad, cx + rad, cy + rad],
            fill=rgba,
            outline=(out_r, out_g, out_b, rgba[3]),
            width=max(1, ss),
        )
        label = str(max(1, int(callout_number or 1)))
        font = ImageFont.load_default()
        draw.text((cx - 3 * ss, cy - 5 * ss), label, fill=(255, 255, 255, rgba[3]), font=font)

    elif tool == "text" and len(scaled_pts) >= 1 and text:
        tx, ty = scaled_pts[0]
        font = ImageFont.load_default()
        draw.text((tx, ty), str(text), fill=rgba, font=font)

    if ss > 1:
        img = img.resize((width, height), resample=Image.Resampling.BILINEAR)
    return np.asarray(img, dtype=np.uint8)


def _extract_fill_mask_array(item: Any, bw: int, bh: int) -> Optional[np.ndarray]:
    if bw <= 0 or bh <= 0:
        return None
    if hasattr(item, "decompress_mask_array") and callable(item.decompress_mask_array):
        try:
            arr = item.decompress_mask_array()
            if isinstance(arr, np.ndarray) and arr.shape == (bh, bw):
                return arr
        except Exception:
            pass
    raw_cm = _extract_ann_field(item, "compressed_mask", None)
    if raw_cm:
        try:
            comp_bytes = decode_json_safe_bytes(raw_cm)
            if comp_bytes:
                raw_bytes = zlib.decompress(comp_bytes)
                if len(raw_bytes) == bw * bh:
                    return np.frombuffer(raw_bytes, dtype=np.uint8).reshape((bh, bw)).copy()
        except Exception:
            pass
    raw_m = _extract_ann_field(item, "mask", None)
    if raw_m is not None:
        try:
            m_arr = decode_json_safe_ndarray(raw_m)
            if isinstance(m_arr, np.ndarray) and m_arr.shape[:2] == (bh, bw):
                return m_arr.astype(np.uint8, copy=False)
        except Exception:
            pass
    return None


def composite_annotations_linear_scrgb(
    scrgb_crop: np.ndarray,
    annotations: Sequence[Any],
    *,
    annotation_white_nits: float = DEFAULT_SDR_WHITE_NITS,
    crop_origin_xy: Tuple[float, float] = (0.0, 0.0),
    coord_scale_xy: Tuple[float, float] = (1.0, 1.0),
    target_dtype: Any = None,
) -> np.ndarray:
    """
    Composites `annotations` directly onto a copy of `scrgb_crop` (`(H, W, 3)` linear scRGB)
    in chronological order using linear-light blending scaled to `annotation_white_nits`:
      - Untouched HDR pixels outside annotation coverage masks remain bit-for-bit identical
        to `scrgb_crop`.
      - `redact` (both `shape_mode="rect"` and `shape_mode="brush"`) irreversibly zeros/overwrites
        underlying HDR float values strictly within the rectangle or brush stroke mask.
      - `blur` and `pixelate` (both `shape_mode="rect"` and `shape_mode="brush"`) operate directly
        on linear-scRGB float values strictly within the rectangle or brush stroke mask.
      - `pen`, `line`, `arrow`, `rect`, `ellipse`, `callout`, `text`, and `fill` convert their
        sRGB colors into linear scRGB scaled by `annotation_white_nits / 80.0` (`1.0 == 80 nits`)
        and blend in linear light.
    """
    out_dt = np.dtype(target_dtype) if target_dtype is not None else scrgb_crop.dtype
    if out_dt not in (np.float16, np.float32):
        out_dt = np.float32

    if not annotations:
        return np.array(scrgb_crop[:, :, :3], dtype=out_dt, copy=True)

    work = np.array(scrgb_crop[:, :, :3], dtype=out_dt, copy=True)
    h, w = int(work.shape[0]), int(work.shape[1])
    eff_nits = clamp_annotation_white_nits(annotation_white_nits)
    ann_white_scale = float(eff_nits / SCRGB_NOMINAL_UNIT_NITS)
    cx, cy = float(crop_origin_xy[0]), float(crop_origin_xy[1])
    sx, sy = float(coord_scale_xy[0]), float(coord_scale_xy[1])
    scale_avg = max(0.25, 0.5 * (sx + sy))

    for item in annotations:
        tool, mode = normalize_annotation_tool_and_mode(item)
        raw_pts = _extract_ann_field(item, "points", ())
        pts = _to_crop_px_points(raw_pts, crop_x=cx, crop_y=cy, scale_x=sx, scale_y=sy)

        color_hex = str(_extract_ann_field(item, "color", "#00E5FF") or "#00E5FF")
        thickness = max(1, int(_extract_ann_field(item, "thickness", 3) or 3))
        opacity_pct = int(_extract_ann_field(item, "opacity", 100) or 100)
        text = str(_extract_ann_field(item, "text", "") or "")
        callout_no = int(_extract_ann_field(item, "callout_number", 0) or 0)
        callout_rad = int(_extract_ann_field(item, "callout_radius", 14) or 14)
        outline_col = str(_extract_ann_field(item, "outline_color", "#FFFFFF") or "#FFFFFF")

        if tool == "fill":
            raw_fb = _extract_ann_field(item, "fill_bbox", None)
            if isinstance(raw_fb, (list, tuple)) and len(raw_fb) == 4:
                bx, by, bw, bh = int(raw_fb[0]), int(raw_fb[1]), int(raw_fb[2]), int(raw_fb[3])
                fmask = _extract_fill_mask_array(item, bw, bh)
                if fmask is not None:
                    op_clamped = max(0, min(100, opacity_pct))
                    if op_clamped <= 0:
                        continue
                    local_bx = int(round((float(bx) - cx) * sx))
                    local_by = int(round((float(by) - cy) * sy))
                    ix0 = max(0, local_bx)
                    iy0 = max(0, local_by)
                    ix1 = min(w, local_bx + bw)
                    iy1 = min(h, local_by + bh)
                    if ix1 > ix0 and iy1 > iy0:
                        sub_m = fmask[(iy0 - local_by) : (iy1 - local_by), (ix0 - local_bx) : (ix1 - local_bx)]
                        active = sub_m > 0
                        if np.any(active):
                            alpha_f32 = ((sub_m[active].astype(np.float32) / 255.0) * (float(op_clamped) / 100.0))[:, np.newaxis]
                            lin_r, lin_g, lin_b = hex_color_to_linear_scrgb(color_hex, white_scale=ann_white_scale)
                            src_lin = np.array([lin_r, lin_g, lin_b], dtype=np.float32)
                            roi_slice = work[iy0:iy1, ix0:ix1]
                            blended = roi_slice[active].astype(np.float32) * (1.0 - alpha_f32) + src_lin * alpha_f32
                            roi_slice[active] = blended.astype(out_dt, copy=False)
                    continue

        if not pts:
            continue

        if tool in ("redact", "blur", "pixelate"):
            explicit_mask: Optional[np.ndarray] = None
            raw_m = _extract_ann_field(item, "mask", None)
            if raw_m is not None:
                try:
                    explicit_mask = decode_json_safe_ndarray(raw_m)
                except Exception:
                    if tool == "redact":
                        raise
                    explicit_mask = None
                if tool == "redact" and (
                    explicit_mask is None
                    or not isinstance(explicit_mask, np.ndarray)
                    or explicit_mask.ndim != 2
                    or str(explicit_mask.dtype) not in ALLOWED_ANNOTATION_MASK_DTYPES
                ):
                    raise ValueError("Invalid or non-2D explicit mask on permanent redaction annotation.")
            box_res = compute_filter_crop_bbox_and_mask(
                pts,
                w,
                h,
                mode=mode,
                thickness=thickness,
                scale_avg=scale_avg,
                explicit_mask=explicit_mask,
            )
            if box_res is None:
                continue
            ix0, iy0, ix1, iy1, mask_arr = box_res

            if tool == "redact":
                apply_permanent_redaction_scrgb(
                    work,
                    ix0,
                    iy0,
                    ix1,
                    iy1,
                    color_hex=color_hex or "#000000",
                    white_scale=ann_white_scale,
                    mask=mask_arr,
                )
            elif tool == "blur":
                raw_br = _extract_ann_field(item, "blur_radius", None)
                if raw_br is not None and isinstance(raw_br, (int, float)) and float(raw_br) > 0:
                    blur_rad = max(2, min(32, int(round(float(raw_br) * scale_avg))))
                else:
                    blur_rad = max(4, min(28, thickness * 2))
                _apply_linear_box_blur_scrgb(
                    work,
                    ix0,
                    iy0,
                    ix1,
                    iy1,
                    radius=blur_rad,
                    passes=2,
                    mask=mask_arr,
                )
            elif tool == "pixelate":
                raw_ps = _extract_ann_field(
                    item,
                    "pixel_size",
                    _extract_ann_field(item, "pixelate_size", None),
                )
                if raw_ps is not None and isinstance(raw_ps, (int, float)) and float(raw_ps) > 0:
                    blk = max(2, int(round(float(raw_ps) * scale_avg)))
                else:
                    blk = max(6, thickness * 3)
                _apply_linear_pixelate_scrgb(
                    work,
                    ix0,
                    iy0,
                    ix1,
                    iy1,
                    block_size=blk,
                    world_offset_x=int(round(cx * sx)),
                    world_offset_y=int(round(cy * sy)),
                    mask=mask_arr,
                )
            continue

        # Compute tight bounding box for vector / shape / text annotation so 4K frames
        # only rasterize and blend the covered region instead of a full 3840x2160 RGBA buffer.
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        pad_x = max(32, thickness * 6 + (max(64, len(text) * 12) if tool == "text" else 0) + (callout_rad * 2 if tool == "callout" else 0))
        pad_y = max(32, thickness * 6 + (48 if tool == "text" else 0) + (callout_rad * 2 if tool == "callout" else 0))
        rx0 = max(0, min(w, int(math.floor(min(xs) - pad_x))))
        ry0 = max(0, min(h, int(math.floor(min(ys) - pad_y))))
        rx1 = max(0, min(w, int(math.ceil(max(xs) + pad_x))))
        ry1 = max(0, min(h, int(math.ceil(max(ys) + pad_y))))
        if rx1 <= rx0 or ry1 <= ry0:
            continue

        rw = rx1 - rx0
        rh = ry1 - ry0
        local_pts = [(p[0] - float(rx0), p[1] - float(ry0)) for p in pts]

        layer_u8 = _rasterize_vector_item_rgba(
            rw,
            rh,
            tool,
            local_pts,
            color_hex=color_hex,
            thickness=thickness,
            opacity_pct=opacity_pct,
            text=text,
            callout_number=callout_no,
            callout_radius=callout_rad,
            outline_color_hex=outline_col,
        )
        alpha_u8 = layer_u8[:, :, 3]
        active_mask = alpha_u8 > 0
        if not np.any(active_mask):
            continue

        alpha_f32 = (alpha_u8[active_mask].astype(np.float32) / 255.0)[:, np.newaxis]
        srgb_norm = layer_u8[active_mask][:, :3].astype(np.float32) / 255.0
        src_lin_scrgb = srgb_channel_to_linear(srgb_norm) * np.float32(ann_white_scale)

        roi_slice = work[ry0:ry1, rx0:rx1]
        blended = roi_slice[active_mask].astype(np.float32) * (1.0 - alpha_f32) + src_lin_scrgb * alpha_f32
        roi_slice[active_mask] = blended.astype(out_dt, copy=False)

    return np.ascontiguousarray(work)
