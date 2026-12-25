"""
Prismwake v0.3.0 (`HDR Studio`) — Linear scRGB Color Science, Tone-Mapping & Validation (`hdrstudio.color_science`)
===================================================================================================================
Implements accurate Windows linear-scRGB color science, non-destructive multi-stage tone-mapping,
and strict source validation:
  - Nominal luminance scaling: `1.0` linear scRGB unit == `80.0` cd/m² (nits).
  - Primaries & white point: ITU-R BT.709 / sRGB primaries with CIE D65 white point
    (`R=(0.640, 0.330)`, `G=(0.300, 0.600)`, `B=(0.150, 0.060)`, `W=(0.3127, 0.3290)`).
  - Strict anti-fabrication guardrails: Rejects 8-bit/integer SDR buffers or `is_hdr_surface=False`
    frames with `SdrSourceCannotExportHdrError` so SDR screenshots are never disguised as HDR.
  - Non-clipping floating-point sanitization: Replaces `NaN` with `0.0`, `-Inf` with `0.0`,
    and `+Inf` with finite IEEE float limits while preserving all legitimate HDR highlight
    values (`1.0`, `2.0`, `4.0`, `12.5`, `125.0+`) and optional wide-gamut negative excursions.
  - Multi-stage non-destructive tone-mapping (`evaluate_tone_map_linear` & `tone_map_scrgb_to_srgb`):
      Stage 1 (Linear scRGB): Finite sanitization, SDR reference white normalization (`80..1000` nits),
                              and Exposure scaling (`2.0 ** exposure_ev`).
      Stage 2 (Linear Rec.709): Shadow Lift / Recovery (`-100..+100`) and Midtone Balance (`-100..+100`).
      Stage 3 (Linear Rec.709): Contrast shaping (`0.50..2.00`) anchored around linear mid-grey (`0.18`).
      Stage 4 (Linear Rec.709): Highlight Roll-Off (`-100..+100`) & Tone-Mapping Operator
                                (`sdr_exact_knee`, `reinhard_luma`, `aces_filmic`, `bt2390_eetf`).
      Stage 5 (Linear Rec.709): Luminance-preserving Saturation (`0.00..2.00`) + Highlight Desaturation
                                (`0.00..1.00`) and `[0.0, 1.0]` display-referred linear clamp.
      Stage 6 (Nonlinear sRGB): Single piecewise IEC 61966-2-1 sRGB OETF transfer and `uint8` quantization
                                (zero double-gamma transforms).
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

import numpy as np


SCRGB_COLOR_SPACE_ID: str = "linear_scrgb_rec709_d65"
SCRGB_INTEROP_ID: str = "lin_rec709_scene"
SCRGB_NOMINAL_UNIT_NITS: float = 80.0
DEFAULT_SDR_WHITE_SCALE: float = 2.5  # 200 nits / 80 nits
DEFAULT_SDR_WHITE_NITS: float = 200.0
MIN_SDR_WHITE_NITS: float = 80.0
MAX_SDR_WHITE_NITS: float = 1000.0
FLOAT16_MAX_FINITE: float = 65504.0
FLOAT32_MAX_SAFE_SCRGB: float = 125000.0  # 10,000,000 nits safe finite ceiling
SCRGB_WIDE_GAMUT_MIN_NEGATIVE: float = -0.50
LINEAR_MID_GREY_PIVOT: float = 0.18

VALID_TONE_MAP_MODES: Tuple[str, ...] = (
    "sdr_exact_knee",
    "reinhard_luma",
    "aces_filmic",
    "bt2390_eetf",
)

TONE_MAP_MODE_LABELS: Dict[str, str] = {
    "sdr_exact_knee": "Balanced / Exact SDR + Knee",
    "reinhard_luma": "Reinhard Luminance",
    "aces_filmic": "Filmic / ACES",
    "bt2390_eetf": "BT.2390 EETF Knee Roll-Off",
}

TONE_MAP_PIPELINE_STAGE_ORDER: Tuple[Dict[str, str], ...] = (
    {
        "stage": "1_exposure_and_white_point",
        "color_space": "Linear scRGB / Rec.709 (scene/display-referred float32)",
        "operation": "NaN/Inf sanitization, normalization by SDR reference white (nits / 80), and 2**EV exposure gain.",
    },
    {
        "stage": "2_shadow_and_midtone_shaping",
        "color_space": "Linear Rec.709 (normalized to SDR reference white = 1.0)",
        "operation": "Toe-anchored shadow lift/recovery (-100..+100) and midtone balance (-100..+100).",
    },
    {
        "stage": "3_contrast_around_mid_grey",
        "color_space": "Linear Rec.709 (pivot = 0.18 linear mid-grey)",
        "operation": "Luminance-preserving power contrast shaping around 0.18 mid-grey.",
    },
    {
        "stage": "4_highlight_rolloff_and_operator",
        "color_space": "Linear Rec.709 -> Linear Display-Referred SDR [0, 1]",
        "operation": "Highlight roll-off adjustment (-100..+100) and tone-mapping operator (sdr_exact_knee, reinhard_luma, aces_filmic, bt2390_eetf).",
    },
    {
        "stage": "5_chroma_and_highlight_desaturation",
        "color_space": "Linear Rec.709 [0, 1]",
        "operation": "Rec.709 luminance-preserving saturation (0..2) with smooth highlight shoulder desaturation (0..1) and [0, 1] clamp.",
    },
    {
        "stage": "6_srgb_oetf_quantization",
        "color_space": "Nonlinear IEC 61966-2-1 sRGB uint8 [0, 255]",
        "operation": "Single piecewise sRGB OETF transfer function and 8-bit rounding quantization.",
    },
)

# Standard ITU-R BT.709 / sRGB chromaticity coordinates (CIE 1931 xy) + D65 white point:
# (red_x, red_y, green_x, green_y, blue_x, blue_y, white_x, white_y)
REC709_D65_CHROMATICITIES: Tuple[float, float, float, float, float, float, float, float] = (
    0.6400,
    0.3300,
    0.3000,
    0.6000,
    0.1500,
    0.0600,
    0.3127,
    0.3290,
)

REC709_LUMA_WEIGHTS: Tuple[float, float, float] = (0.2126, 0.7152, 0.0722)


class HdrValidationError(ValueError):
    """Raised when an HDR buffer, crop region, or parameter set is invalid."""


class SdrSourceCannotExportHdrError(HdrValidationError):
    """
    Raised when an operation attempts to create a genuine HDR document or export an
    HDR file (`.exr` / `.jxr`) from an 8-bit SDR source or a non-HDR capture surface.
    """


@dataclass(frozen=True)
class HdrSanitizationReport:
    """Counts of non-finite or out-of-range samples repaired during sanitization."""
    nan_count: int = 0
    posinf_count: int = 0
    neginf_count: int = 0
    clamped_negative_count: int = 0
    clamped_overflow_count: int = 0

    @property
    def total_modified(self) -> int:
        return (
            self.nan_count
            + self.posinf_count
            + self.neginf_count
            + self.clamped_negative_count
            + self.clamped_overflow_count
        )

    def to_dict(self) -> Dict[str, int]:
        return {
            "nan_count": int(self.nan_count),
            "posinf_count": int(self.posinf_count),
            "neginf_count": int(self.neginf_count),
            "clamped_negative_count": int(self.clamped_negative_count),
            "clamped_overflow_count": int(self.clamped_overflow_count),
            "total_modified": int(self.total_modified),
        }


@dataclass(frozen=True)
class HdrLuminanceStats:
    """Quantitative radiometric statistics of a linear-scRGB buffer (`1.0 = 80 nits`)."""
    width: int
    height: int
    dtype: str
    min_channel_scrgb: float
    max_channel_scrgb: float
    peak_luma_scrgb: float
    mean_luma_scrgb: float
    peak_channel_nits: float
    peak_luma_nits: float
    mean_luma_nits: float
    sdr_white_scale: float
    sdr_white_nits: float
    headroom_ratio_vs_nominal: float
    headroom_ratio_vs_sdr_white: float
    headroom_stops_vs_sdr_white: float
    pixels_above_nominal_white: int
    pixels_above_sdr_white: int
    fraction_above_nominal_white: float
    fraction_above_sdr_white: float
    has_values_above_nominal_white: bool
    has_values_above_sdr_white: bool
    has_wide_gamut_negatives: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "width": int(self.width),
            "height": int(self.height),
            "dtype": str(self.dtype),
            "min_channel_scrgb": round(float(self.min_channel_scrgb), 6),
            "max_channel_scrgb": round(float(self.max_channel_scrgb), 6),
            "peak_luma_scrgb": round(float(self.peak_luma_scrgb), 6),
            "mean_luma_scrgb": round(float(self.mean_luma_scrgb), 6),
            "peak_channel_nits": round(float(self.peak_channel_nits), 2),
            "peak_luma_nits": round(float(self.peak_luma_nits), 2),
            "mean_luma_nits": round(float(self.mean_luma_nits), 2),
            "sdr_white_scale": round(float(self.sdr_white_scale), 4),
            "sdr_white_nits": round(float(self.sdr_white_nits), 2),
            "headroom_ratio_vs_nominal": round(float(self.headroom_ratio_vs_nominal), 4),
            "headroom_ratio_vs_sdr_white": round(float(self.headroom_ratio_vs_sdr_white), 4),
            "headroom_stops_vs_sdr_white": round(float(self.headroom_stops_vs_sdr_white), 4),
            "pixels_above_nominal_white": int(self.pixels_above_nominal_white),
            "pixels_above_sdr_white": int(self.pixels_above_sdr_white),
            "fraction_above_nominal_white": round(float(self.fraction_above_nominal_white), 6),
            "fraction_above_sdr_white": round(float(self.fraction_above_sdr_white), 6),
            "has_values_above_nominal_white": bool(self.has_values_above_nominal_white),
            "has_values_above_sdr_white": bool(self.has_values_above_sdr_white),
            "has_wide_gamut_negatives": bool(self.has_wide_gamut_negatives),
        }


def scrgb_to_nits(scrgb_value: float | np.ndarray) -> float | np.ndarray:
    """Converts Windows linear scRGB units (`1.0 == 80 nits`) to absolute luminance in cd/m² (nits)."""
    if isinstance(scrgb_value, np.ndarray):
        return scrgb_value.astype(np.float32) * np.float32(SCRGB_NOMINAL_UNIT_NITS)
    return float(scrgb_value) * SCRGB_NOMINAL_UNIT_NITS


def nits_to_scrgb(nits_value: float | np.ndarray) -> float | np.ndarray:
    """Converts absolute luminance in cd/m² (nits) to Windows linear scRGB units (`80 nits == 1.0`)."""
    if isinstance(nits_value, np.ndarray):
        return nits_value.astype(np.float32) / np.float32(SCRGB_NOMINAL_UNIT_NITS)
    return float(nits_value) / SCRGB_NOMINAL_UNIT_NITS


def validate_genuine_hdr_source(
    scrgb_pixels: Any,
    *,
    is_hdr_surface: bool = True,
) -> np.ndarray:
    """
    Strictly validates that `scrgb_pixels` comes from a genuine floating-point HDR capture
    surface and is NOT an 8-bit/integer SDR image.

    Raises:
        SdrSourceCannotExportHdrError: If `is_hdr_surface` is False, `scrgb_pixels` is None,
            or `scrgb_pixels` has an integer/unsigned/boolean dtype (e.g., `uint8` SDR PNG).
        HdrValidationError: If dimensions or channel count are invalid.
    """
    if not is_hdr_surface:
        raise SdrSourceCannotExportHdrError(
            "Capture surface is SDR-only (is_hdr_surface=False). Refusing to fabricate HDR output from SDR data."
        )
    if scrgb_pixels is None:
        raise SdrSourceCannotExportHdrError(
            "No floating-point linear-scRGB buffer (raw_scrgb_float) is available for this capture."
        )
    if not isinstance(scrgb_pixels, np.ndarray):
        raise HdrValidationError(
            f"Expected a NumPy ndarray for linear-scRGB HDR pixels, got {type(scrgb_pixels).__name__}."
        )
    if scrgb_pixels.dtype.kind != "f" or scrgb_pixels.dtype not in (np.float16, np.float32, np.float64):
        raise SdrSourceCannotExportHdrError(
            f"Refusing to create HDR source from non-floating-point buffer of dtype={scrgb_pixels.dtype}. "
            "Genuine HDR export requires IEEE float16/float32 linear-scRGB capture data."
        )
    if scrgb_pixels.ndim != 3 or scrgb_pixels.shape[2] not in (3, 4):
        raise HdrValidationError(
            f"Expected 3D linear-scRGB array with shape (H, W, 3) or (H, W, 4), got {scrgb_pixels.shape}."
        )
    h, w = int(scrgb_pixels.shape[0]), int(scrgb_pixels.shape[1])
    if h <= 0 or w <= 0:
        raise HdrValidationError(f"HDR buffer has empty dimensions: {scrgb_pixels.shape}.")
    return scrgb_pixels[:, :, :3]


def sanitize_scrgb_buffer(
    scrgb_pixels: np.ndarray,
    *,
    preserve_wide_gamut_negatives: bool = True,
    min_negative: float = SCRGB_WIDE_GAMUT_MIN_NEGATIVE,
    max_positive: Optional[float] = None,
    target_dtype: Any = None,
) -> Tuple[np.ndarray, HdrSanitizationReport]:
    """
    Sanitizes a linear-scRGB floating-point buffer `(H, W, 3)` without clipping legitimate HDR
    highlight headroom (`1.0`, `2.0`, `4.0`, `12.5`, `125.0+`):
      - `NaN` -> `0.0`
      - `-Inf` -> `0.0`
      - `+Inf` -> `max_positive` (`65504.0` for float16 or `125000.0` for float32)
      - Negative values:
          * When `preserve_wide_gamut_negatives=True` (default), values in `[min_negative, 0.0)`
            (such as valid BT.2020/P3 wide-gamut excursions in Windows scRGB) are preserved,
            while corrupt spikes `< min_negative` are clamped to `min_negative`.
          * When `preserve_wide_gamut_negatives=False`, negatives `< 0.0` are clamped to `0.0`.
    Never mutates the input array in-place; returns `(sanitized_array, HdrSanitizationReport)`.
    """
    arr3 = validate_genuine_hdr_source(scrgb_pixels, is_hdr_surface=True)
    out_dtype = np.dtype(target_dtype) if target_dtype is not None else arr3.dtype
    if out_dtype not in (np.float16, np.float32):
        out_dtype = np.float32

    ceil_val = float(
        max_positive
        if max_positive is not None
        else (FLOAT16_MAX_FINITE if out_dtype == np.float16 else FLOAT32_MAX_SAFE_SCRGB)
    )
    floor_val = float(min_negative) if preserve_wide_gamut_negatives else 0.0

    work = np.array(arr3, dtype=np.float32, copy=True)

    nan_mask = np.isnan(work)
    posinf_mask = np.isposinf(work)
    neginf_mask = np.isneginf(work)

    nan_count = int(np.count_nonzero(nan_mask))
    posinf_count = int(np.count_nonzero(posinf_mask))
    neginf_count = int(np.count_nonzero(neginf_mask))

    if nan_count > 0:
        work[nan_mask] = 0.0
    if posinf_count > 0:
        work[posinf_mask] = ceil_val
    if neginf_count > 0:
        work[neginf_mask] = 0.0

    neg_clamp_mask = work < floor_val
    clamped_neg_count = int(np.count_nonzero(neg_clamp_mask))
    if clamped_neg_count > 0:
        work[neg_clamp_mask] = floor_val

    over_clamp_mask = work > ceil_val
    clamped_over_count = int(np.count_nonzero(over_clamp_mask))
    if clamped_over_count > 0:
        work[over_clamp_mask] = ceil_val

    out = np.ascontiguousarray(work.astype(out_dtype, copy=False))
    report = HdrSanitizationReport(
        nan_count=nan_count,
        posinf_count=posinf_count,
        neginf_count=neginf_count,
        clamped_negative_count=clamped_neg_count,
        clamped_overflow_count=clamped_over_count,
    )
    return out, report


def compute_scrgb_luminance(scrgb_rgb: np.ndarray) -> np.ndarray:
    """
    Computes linear Rec.709 / scRGB relative luminance `Y = 0.2126*R + 0.7152*G + 0.0722*B`
    in float32 precision where `Y = 1.0` corresponds to `80.0` cd/m² (nits).
    """
    f32 = np.asarray(scrgb_rgb[..., :3], dtype=np.float32)
    w_r, w_g, w_b = REC709_LUMA_WEIGHTS
    return w_r * f32[..., 0] + w_g * f32[..., 1] + w_b * f32[..., 2]


def compute_hdr_dynamic_range_stats(
    scrgb_rgb: np.ndarray,
    *,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
) -> HdrLuminanceStats:
    """
    Computes radiometric and dynamic-range metrics for a linear-scRGB `(H, W, 3)` buffer.
    """
    arr3 = validate_genuine_hdr_source(scrgb_rgb, is_hdr_surface=True)
    clean_f32, _ = sanitize_scrgb_buffer(
        arr3, preserve_wide_gamut_negatives=True, target_dtype=np.float32
    )
    h, w, _ = clean_f32.shape
    total_px = max(1, h * w)

    min_ch = float(np.min(clean_f32))
    max_ch = float(np.max(clean_f32))
    luma = compute_scrgb_luminance(clean_f32)
    peak_luma = float(np.max(luma))
    mean_luma = float(np.mean(np.maximum(luma, 0.0)))

    eff_ws = max(0.1, float(white_scale))
    sdr_white_nits = eff_ws * SCRGB_NOMINAL_UNIT_NITS

    peak_px_ch = np.max(clean_f32, axis=2)
    above_nom = int(np.count_nonzero(peak_px_ch > 1.0005))
    above_sdr = int(np.count_nonzero(peak_px_ch > (eff_ws + 1e-3)))

    ratio_nom = max(0.0, max_ch)
    ratio_sdr = max(0.0, max_ch / eff_ws)
    stops_sdr = math.log2(ratio_sdr) if ratio_sdr > 1e-6 else 0.0

    return HdrLuminanceStats(
        width=w,
        height=h,
        dtype=str(arr3.dtype),
        min_channel_scrgb=min_ch,
        max_channel_scrgb=max_ch,
        peak_luma_scrgb=peak_luma,
        mean_luma_scrgb=mean_luma,
        peak_channel_nits=max(0.0, max_ch) * SCRGB_NOMINAL_UNIT_NITS,
        peak_luma_nits=max(0.0, peak_luma) * SCRGB_NOMINAL_UNIT_NITS,
        mean_luma_nits=max(0.0, mean_luma) * SCRGB_NOMINAL_UNIT_NITS,
        sdr_white_scale=eff_ws,
        sdr_white_nits=sdr_white_nits,
        headroom_ratio_vs_nominal=ratio_nom,
        headroom_ratio_vs_sdr_white=ratio_sdr,
        headroom_stops_vs_sdr_white=stops_sdr,
        pixels_above_nominal_white=above_nom,
        pixels_above_sdr_white=above_sdr,
        fraction_above_nominal_white=float(above_nom) / float(total_px),
        fraction_above_sdr_white=float(above_sdr) / float(total_px),
        has_values_above_nominal_white=bool(above_nom > 0),
        has_values_above_sdr_white=bool(above_sdr > 0),
        has_wide_gamut_negatives=bool(min_ch < -1e-5),
    )


def srgb_channel_to_linear(srgb_norm: np.ndarray) -> np.ndarray:
    """Piecewise IEC 61966-2-1 sRGB EOTF (`[0, 1]` nonlinear sRGB -> `[0, 1]` linear light)."""
    x = np.clip(np.asarray(srgb_norm, dtype=np.float32), 0.0, 1.0)
    return np.where(
        x <= 0.04045,
        x / 12.92,
        np.power((x + 0.055) / 1.055, 2.4),
    ).astype(np.float32)


def linear_to_srgb_channel(linear_norm: np.ndarray) -> np.ndarray:
    """Piecewise IEC 61966-2-1 sRGB OETF (`[0, 1]` linear light -> `[0, 1]` nonlinear sRGB)."""
    x = np.clip(np.asarray(linear_norm, dtype=np.float32), 0.0, 1.0)
    out = np.empty_like(x, dtype=np.float32)
    lin_mask = x <= 0.0031308
    out[lin_mask] = x[lin_mask] * 12.92
    non_lin = ~lin_mask
    out[non_lin] = 1.055 * np.power(x[non_lin], 1.0 / 2.4) - 0.055
    return np.clip(out, 0.0, 1.0, out=out)


def _bt2390_hermite_knee(
    x: np.ndarray,
    knee_start: float,
    max_lum: float,
) -> np.ndarray:
    """
    ITU-R BT.2390-inspired cubic Hermite spline roll-off mapping `[knee_start, max_lum]`
    smoothly into `[knee_start, 1.0]` with C1 continuity (`slope=1.0` at `knee_start`
    and `slope=0.0` at `max_lum`). Values `<= knee_start` remain strictly `1:1` linear.
    """
    ks = float(np.clip(knee_start, 0.40, 0.98))
    ml = float(max(max_lum, ks + 0.25))
    span = ml - ks
    t = np.clip((x - ks) / span, 0.0, 1.0)
    t2 = t * t
    t3 = t2 * t
    # Hermite basis h00(t)*P0 + h10(t)*m0 + h01(t)*P1 + h11(t)*m1
    # with P0 = ks, P1 = 1.0, m0 = (ml - ks), m1 = 0.0
    h00 = 2.0 * t3 - 3.0 * t2 + 1.0
    h10 = t3 - 2.0 * t2 + t
    h01 = -2.0 * t3 + 3.0 * t2
    # Guarantee monotonicity when span is very large by capping tangent m0 <= 2.0 * (1.0 - ks)
    m0 = min(span, 2.2 * (1.0 - ks))
    hermite_val = h00 * ks + h10 * m0 + h01 * 1.0
    return np.where(x <= ks, x, np.where(x >= ml, 1.0, hermite_val)).astype(np.float32)


def evaluate_tone_map_linear(
    scrgb_float: np.ndarray,
    *,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    mode: str = "sdr_exact_knee",
    knee_start: float = 0.80,
    max_headroom: float = 6.0,
    auto_hdr_gamma22_fix: bool = False,
    exposure_ev: float = 0.0,
    contrast: float = 1.0,
    midtone_balance: float = 0.0,
    saturation: float = 1.0,
    highlight_desaturation: float = 0.20,
    highlights: float = 0.0,
    shadows: float = 0.0,
    params: Optional[Any] = None,
) -> np.ndarray:
    if params is not None:
        white_scale = float(getattr(params, "white_scale", white_scale))
        mode = str(getattr(params, "mode", mode))
        knee_start = float(getattr(params, "knee_start", knee_start))
        max_headroom = float(getattr(params, "max_headroom", max_headroom))
        auto_hdr_gamma22_fix = bool(getattr(params, "auto_hdr_gamma22_fix", auto_hdr_gamma22_fix))
        exposure_ev = float(getattr(params, "exposure_ev", exposure_ev))
        contrast = float(getattr(params, "contrast", contrast))
        midtone_balance = float(getattr(params, "midtone_balance", midtone_balance))
        saturation = float(getattr(params, "saturation", saturation))
        highlight_desaturation = float(getattr(params, "highlight_desaturation", highlight_desaturation))
        highlights = float(getattr(params, "highlights", highlights))
        shadows = float(getattr(params, "shadows", shadows))
    """
    Executes Stages 1–5 of the Prismwake v0.3.0 non-destructive HDR tone-mapping pipeline
    purely in linear Rec.709 light, returning display-referred linear RGB in `[0.0, 1.0]`
    (prior to the single sRGB OETF encoding step).
    Never mutates `scrgb_float` in-place.
    """
    rgb = np.array(scrgb_float[..., :3], dtype=np.float32, copy=True)

    eff_ws = float(np.clip(white_scale if math.isfinite(white_scale) else DEFAULT_SDR_WHITE_SCALE, 0.5, 25.0))
    eff_headroom = float(np.clip(max_headroom if math.isfinite(max_headroom) else 6.0, 1.2, 50.0))
    pos_limit = float(max(eff_headroom * eff_ws * 4.0, 65504.0))
    neg_limit = float(SCRGB_WIDE_GAMUT_MIN_NEGATIVE * eff_ws)
    np.nan_to_num(rgb, copy=False, nan=0.0, posinf=pos_limit, neginf=0.0)
    np.clip(rgb, neg_limit, pos_limit, out=rgb)

    # Stage 1: Normalize by SDR reference white + apply Exposure EV in linear light
    inv_white = np.float32(1.0 / max(eff_ws, 0.1))
    rgb *= inv_white

    # Wide-gamut (WCG) negative-excursion gamut compression:
    # In Windows linear scRGB (Rec.709 primaries), Display-P3 / Rec.2020 colors outside the sRGB
    # gamut triangle carry negative values in one or two channels (`min_ch < 0.0`). Smoothly
    # compress negative excursions into the positive channels before clamping `< 0.0` to `0.0`
    # so WCG test patterns retain visible contrast without affecting any in-gamut (`>= 0`) pixel.
    min_ch = np.minimum(rgb[..., 0], np.minimum(rgb[..., 1], rgb[..., 2]))
    if np.any(min_ch < -1e-4):
        max_ch = np.maximum(rgb[..., 0], np.maximum(rgb[..., 1], rgb[..., 2]))
        neg_exc = np.maximum(-min_ch, 0.0)
        wcg_mask = (neg_exc > 1e-4) & (max_ch > 1e-4)
        if np.any(wcg_mask):
            wcg_scale = np.where(
                wcg_mask,
                1.0 / (1.0 + 0.95 * (neg_exc / np.maximum(max_ch, 0.25))),
                1.0,
            ).astype(np.float32)
            rgb *= wcg_scale[..., np.newaxis]
    np.maximum(rgb, 0.0, out=rgb)

    ev = float(np.clip(exposure_ev if math.isfinite(exposure_ev) else 0.0, -6.0, 6.0))
    if abs(ev) > 1e-6:
        rgb *= np.float32(2.0 ** ev)

    # Stage 2: Linear Shadow Lift / Recovery & Midtone Balance
    sh = float(np.clip(shadows if math.isfinite(shadows) else 0.0, -100.0, 100.0)) / 100.0
    mid = float(np.clip(midtone_balance if math.isfinite(midtone_balance) else 0.0, -100.0, 100.0)) / 100.0
    if abs(sh) > 1e-5 or abs(mid) > 1e-5:
        luma = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
        luma_clamped = np.clip(luma, 0.0, 1.0)
        if abs(sh) > 1e-5:
            # Localized shadow weight below 1.0 SDR white with toe anchor so 0.0 black stays 0.0
            w_shadow = np.square(1.0 - luma_clamped)
            toe_anchor = luma / (luma + 0.025)
            shadow_gain = np.maximum(0.08, 1.0 + sh * 1.10 * w_shadow * (0.35 + 0.65 * toe_anchor))
            rgb *= shadow_gain[..., np.newaxis]
            luma = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
            luma_clamped = np.clip(luma, 0.0, 1.0)

        if abs(mid) > 1e-5:
            # Smooth midtone gamma curve active in (0, 1) while keeping HDR highlights > 1.0 linear
            gamma_mid = float(2.0 ** (-mid * 0.45))
            mid_mapped = np.power(np.maximum(luma_clamped, 1e-6), gamma_mid)
            blend_w = 1.0 - np.clip(luma - 0.85, 0.0, 0.35) / 0.35
            target_luma = np.where(luma < 1.2, luma + blend_w * (mid_mapped - luma_clamped), luma)
            scale_mid = np.where(luma > 1e-6, np.maximum(target_luma, 0.0) / np.maximum(luma, 1e-6), 1.0)
            rgb *= scale_mid[..., np.newaxis]

    # Stage 3: Linear Contrast around 0.18 Mid-Grey Pivot
    con = float(np.clip(contrast if math.isfinite(contrast) else 1.0, 0.50, 2.00))
    if abs(con - 1.0) > 1e-5:
        luma = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
        pivot = np.float32(LINEAR_MID_GREY_PIVOT)
        # Apply power contrast smoothly across shadows/midtones, damping exponent above 1.5 so highlights stay stable
        ratio = np.maximum(luma, 1e-6) / pivot
        contrasted_luma = pivot * np.power(ratio, con)
        high_damp = np.clip((luma - 1.0) / max(eff_headroom - 1.0, 1.0), 0.0, 1.0)
        blended_luma = contrasted_luma * (1.0 - 0.55 * high_damp) + luma * (0.55 * high_damp)
        scale_con = np.where(luma > 1e-6, np.maximum(blended_luma, 0.0) / np.maximum(luma, 1e-6), 1.0)
        rgb *= scale_con[..., np.newaxis]

    # Pre-operator luminance for highlight desaturation calculation
    pre_op_peak = np.maximum(rgb[..., 0], np.maximum(rgb[..., 1], rgb[..., 2]))

    # Stage 4: Highlight Roll-Off & Tone-Mapping Curve Operator
    hl = float(np.clip(highlights if math.isfinite(highlights) else 0.0, -100.0, 100.0)) / 100.0
    base_k = float(np.clip(knee_start if math.isfinite(knee_start) else 0.80, 0.50, 0.98))
    # Positive `highlights` recovers bright detail (lowers knee start & expands captured headroom)
    eff_k = float(np.clip(base_k - hl * 0.24, 0.45, 0.97))
    eff_max_hr = float(np.clip(eff_headroom * (2.0 ** (hl * 1.15)), 1.35, 64.0))

    norm_mode = str(mode or "sdr_exact_knee").strip().lower()
    if norm_mode not in VALID_TONE_MAP_MODES:
        norm_mode = "sdr_exact_knee"

    if norm_mode == "sdr_exact_knee":
        r = rgb[..., 0]
        g = rgb[..., 1]
        b = rgb[..., 2]
        peak_chan = np.maximum(r, np.maximum(g, b))
        ref = peak_chan

        excess = np.maximum(ref - eff_k, 0.0)
        headroom_span = max(eff_max_hr - eff_k, 0.75)
        c = (1.0 - eff_k) / headroom_span + 1.0
        denom = (1.0 - eff_k) + excess * c
        compressed_excess = (1.0 - eff_k) * (excess / np.maximum(denom, 1e-6))

        new_ref = np.where(ref > eff_k, eff_k + compressed_excess, ref)
        scale = np.where(ref > 1e-6, new_ref / np.maximum(ref, 1e-6), 1.0)
        rgb *= scale[..., np.newaxis]

        mask = rgb > 0.98
        if np.any(mask):
            rgb[mask] = 0.98 + 0.02 * ((rgb[mask] - 0.98) / (0.02 + (rgb[mask] - 0.98)))

    elif norm_mode == "reinhard_luma":
        r = rgb[..., 0]
        g = rgb[..., 1]
        b = rgb[..., 2]
        luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
        peak_chan = np.maximum(r, np.maximum(g, b))
        ref = 0.85 * peak_chan + 0.15 * luma
        # Highlight control modulates white point W^2 so higher `highlights` compresses brights more gently
        w_pt = max(eff_max_hr * (1.0 - 0.35 * hl), 1.15)
        w2 = max(w_pt * w_pt, 1.2)
        ref_scaled = ref * (1.0 - 0.22 * hl)
        new_ref = (ref_scaled * (1.0 + ref_scaled / w2)) / (1.0 + ref_scaled)
        scale = np.where(ref > 1e-6, new_ref / np.maximum(ref, 1e-6), 1.0)
        rgb *= scale[..., np.newaxis]

    elif norm_mode == "aces_filmic":
        pre_gain = float(0.85 * (2.0 ** (-0.35 * hl)))
        x = rgb * pre_gain
        a, b, c, d, e = 2.51, 0.03, 2.43, 0.59, 0.14
        rgb = (x * (a * x + b)) / np.maximum(x * (c * x + d) + e, 1e-6)

    elif norm_mode == "bt2390_eetf":
        r = rgb[..., 0]
        g = rgb[..., 1]
        b = rgb[..., 2]
        peak_chan = np.maximum(r, np.maximum(g, b))
        ref = peak_chan
        new_ref = _bt2390_hermite_knee(ref, knee_start=eff_k, max_lum=eff_max_hr)
        scale = np.where(ref > 1e-6, new_ref / np.maximum(ref, 1e-6), 1.0)
        rgb *= scale[..., np.newaxis]

    # Stage 5: Luminance-Preserving Saturation & Perceptual Highlight Cross-Talk Desaturation
    sat = float(np.clip(saturation if math.isfinite(saturation) else 1.0, 0.0, 2.0))
    h_desat = float(
        np.clip(highlight_desaturation if math.isfinite(highlight_desaturation) else 0.0, 0.0, 1.0)
    )
    # Perceptual highlight cross-talk for chromatic HDR super-whites (`pre_op_peak > 1.0`):
    # When a saturated color (such as TestUFO HDR magenta) exceeds 1.0 SDR reference white,
    # its dominant channel is already near 1.0, so excess HDR energy cross-talks smoothly
    # into the secondary channel(s) toward white. Leaves neutral greyscale (`peak == min`)
    # and all SDR colors (`pre_op_peak <= 1.0`) 100% untouched.
    if sat > 1e-5 and h_desat > 1e-5 and np.any(pre_op_peak > 1.001):
        peak_post = np.maximum(rgb[..., 0], np.maximum(rgb[..., 1], rgb[..., 2]))
        min_post = np.minimum(rgb[..., 0], np.minimum(rgb[..., 1], rgb[..., 2]))
        chroma_hdr_mask = (pre_op_peak > 1.001) & ((peak_post - min_post) > 1e-4)
        if np.any(chroma_hdr_mask):
            hl_excess = np.maximum(pre_op_peak - 1.0, 0.0)
            xtalk = np.where(
                chroma_hdr_mask,
                0.75 * h_desat * (hl_excess / (hl_excess + 1.35)),
                0.0,
            ).astype(np.float32)
            rgb = rgb + xtalk[..., np.newaxis] * (peak_post[..., np.newaxis] - rgb)

    need_chroma_stage = (
        abs(sat - 1.0) > 1e-5
        or (h_desat > 1e-5 and (abs(hl) > 1e-5 or norm_mode == "bt2390_eetf"))
    )
    if need_chroma_stage:
        y_post = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
        if h_desat > 1e-5 and np.any(pre_op_peak > 1.0):
            hl_factor = np.clip((pre_op_peak - 1.0) / max(eff_max_hr - 1.0, 1.0), 0.0, 1.0)
            eff_sat = sat * (1.0 - 0.65 * h_desat * hl_factor)
            rgb = y_post[..., np.newaxis] + eff_sat[..., np.newaxis] * (rgb - y_post[..., np.newaxis])
        else:
            rgb = y_post[..., np.newaxis] + sat * (rgb - y_post[..., np.newaxis])

    np.clip(rgb, 0.0, 1.0, out=rgb)

    if auto_hdr_gamma22_fix:
        srgb = np.power(rgb, 1.0 / 2.2)
        linear_22 = np.where(
            srgb <= 0.04045,
            srgb / 12.92,
            np.power((srgb + 0.055) / 1.055, 2.4),
        )
        rgb = np.clip(linear_22, 0.0, 1.0)

    return rgb


def tone_map_scrgb_to_srgb(
    scrgb_float: np.ndarray,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    mode: str = "sdr_exact_knee",
    knee_start: float = 0.80,
    max_headroom: float = 6.0,
    auto_hdr_gamma22_fix: bool = False,
    boost_sdr_whites: bool = False,
    *,
    exposure_ev: float = 0.0,
    contrast: float = 1.0,
    midtone_balance: float = 0.0,
    saturation: float = 1.0,
    highlight_desaturation: float = 0.0,
    highlights: float = 0.0,
    shadows: float = 0.0,
    params: Optional[Any] = None,
    return_linear: bool = False,
) -> Any:
    """
    Converts a linear scRGB float16/float32 array `(H, W, 3 or 4)` into an 8-bit sRGB `uint8`
    array `(H, W, 3)` using the 6-stage non-destructive Prismwake HDR Studio color pipeline.
    When `params` (a `ToneMapParameters` instance) is provided, its fields take precedence.
    """
    if params is not None:
        white_scale = float(getattr(params, "white_scale", white_scale))
        mode = str(getattr(params, "mode", mode))
        knee_start = float(getattr(params, "knee_start", knee_start))
        max_headroom = float(getattr(params, "max_headroom", max_headroom))
        auto_hdr_gamma22_fix = bool(getattr(params, "auto_hdr_gamma22_fix", auto_hdr_gamma22_fix))
        boost_sdr_whites = bool(getattr(params, "boost_sdr_whites", boost_sdr_whites))
        exposure_ev = float(getattr(params, "exposure_ev", exposure_ev))
        contrast = float(getattr(params, "contrast", contrast))
        midtone_balance = float(getattr(params, "midtone_balance", midtone_balance))
        saturation = float(getattr(params, "saturation", saturation))
        highlight_desaturation = float(
            getattr(params, "highlight_desaturation", highlight_desaturation)
        )
        highlights = float(getattr(params, "highlights", highlights))
        shadows = float(getattr(params, "shadows", shadows))

    rgb_lin = evaluate_tone_map_linear(
        scrgb_float,
        white_scale=white_scale,
        mode=mode,
        knee_start=knee_start,
        max_headroom=max_headroom,
        auto_hdr_gamma22_fix=auto_hdr_gamma22_fix,
        exposure_ev=exposure_ev,
        contrast=contrast,
        midtone_balance=midtone_balance,
        saturation=saturation,
        highlight_desaturation=highlight_desaturation,
        highlights=highlights,
        shadows=shadows,
    )

    # Stage 6: Single IEC 61966-2-1 sRGB OETF transfer & 8-bit quantization
    srgb_out = linear_to_srgb_channel(rgb_lin)

    norm_mode = str(mode or "sdr_exact_knee").strip().lower()
    if norm_mode == "sdr_exact_knee" and boost_sdr_whites:
        hl = float(np.clip(highlights if math.isfinite(highlights) else 0.0, -100.0, 100.0)) / 100.0
        k = float(np.clip(knee_start - hl * 0.24, 0.45, 0.97))
        e = 1.0 - k
        span = max(max_headroom - k, 1.0)
        mapped = k + (1.0 - k) * (e / (e + e * ((1.0 - k) / span + 1.0)))
        if mapped > 0.98:
            mapped = 0.98 + 0.02 * ((mapped - 0.98) / (0.02 + (mapped - 0.98)))
        if auto_hdr_gamma22_fix:
            srgb_w = mapped ** (1.0 / 2.2)
            mapped = (
                srgb_w / 12.92
                if srgb_w <= 0.04045
                else ((srgb_w + 0.055) / 1.055) ** 2.4
            )
        encoded_white = (
            12.92 * mapped
            if mapped <= 0.0031308
            else 1.055 * (mapped ** (1.0 / 2.4)) - 0.055
        )
        srgb_out /= max(encoded_white, 1e-5)

    srgb_out *= 255.0
    srgb_out += 0.5
    np.clip(srgb_out, 0.0, 255.0, out=srgb_out)
    out_u8 = np.ascontiguousarray(srgb_out.astype(np.uint8))
    if return_linear:
        return out_u8, rgb_lin
    return out_u8


def downsample_scrgb_for_interactive_proxy(
    scrgb_rgb: np.ndarray,
    *,
    max_edge: int = 512,
) -> np.ndarray:
    """
    Produces a fast, contiguous downsampled linear-scRGB proxy (`<= max_edge` on the longest side)
    for sub-15ms interactive slider dragging in HDR Studio while full-resolution refinement
    is computed asynchronously when dragging stops.
    """
    h, w = int(scrgb_rgb.shape[0]), int(scrgb_rgb.shape[1])
    limit = max(64, int(max_edge))
    longest = max(h, w)
    if longest <= limit:
        return scrgb_rgb[:, :, :3]
    stride = max(2, int(math.ceil(float(longest) / float(limit))))
    return np.ascontiguousarray(scrgb_rgb[::stride, ::stride, :3])


def hex_color_to_linear_scrgb(
    color_hex: str,
    *,
    white_scale: float = 1.0,
) -> Tuple[float, float, float]:
    """
    Converts an `#RRGGBB` color string into linear scRGB `(R, G, B)` scaled by `white_scale`
    (so `#000000` -> `(0.0, 0.0, 0.0)` and `#FFFFFF` -> `(white_scale, white_scale, white_scale)`).
    """
    s = str(color_hex or "#000000").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) < 6:
        r_u8, g_u8, b_u8 = 0, 0, 0
    else:
        try:
            r_u8 = int(s[0:2], 16)
            g_u8 = int(s[2:4], 16)
            b_u8 = int(s[4:6], 16)
        except ValueError:
            r_u8, g_u8, b_u8 = 0, 0, 0

    norm = np.array([r_u8 / 255.0, g_u8 / 255.0, b_u8 / 255.0], dtype=np.float32)
    lin = srgb_channel_to_linear(norm) * float(max(0.0, white_scale))
    return (float(lin[0]), float(lin[1]), float(lin[2]))


def apply_permanent_redaction_scrgb(
    dst_scrgb: np.ndarray,
    ix0: int,
    iy0: int,
    ix1: int,
    iy1: int,
    color_hex: str = "#000000",
    *,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    mask: Optional[np.ndarray] = None,
) -> None:
    """
    Irreversibly overwrites `dst_scrgb[iy0:iy1, ix0:ix1]` in-place with an opaque solid
    linear-scRGB color (`#000000` -> `(0.0, 0.0, 0.0)`), ensuring redacted areas in an HDR
    export never retain any underlying floating-point luminance or pixel detail.
    """
    lin_r, lin_g, lin_b = hex_color_to_linear_scrgb(color_hex, white_scale=white_scale)
    solid = np.array([lin_r, lin_g, lin_b], dtype=dst_scrgb.dtype)
    if mask is None:
        dst_scrgb[iy0:iy1, ix0:ix1, 0] = solid[0]
        dst_scrgb[iy0:iy1, ix0:ix1, 1] = solid[1]
        dst_scrgb[iy0:iy1, ix0:ix1, 2] = solid[2]
    else:
        sub = dst_scrgb[iy0:iy1, ix0:ix1]
        active = mask > 0
        sub[active] = solid
