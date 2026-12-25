"""
Prismwake v0.3.0 (`HDR Studio`) — Luminance Histogram, Nits Scope & SDR Clipping Overlay (`hdrstudio.scopes`)
=============================================================================================================
Computes real-time radiometric HDR scopes and SDR clipping diagnostics directly from linear-scRGB
floating-point buffers (`1.0 scRGB == 80.0 cd/m² (nits)`):
  - Log10-scaled luminance histogram across `0.1` to `10,000.0` nits (`num_bins=64` default) using
    ITU-R BT.709 luminance weights (`0.2126*R + 0.7152*G + 0.0722*B`).
  - Optional per-channel R, G, B linear-nits histograms on the same log10 scale.
  - Normalized marker coordinates (`[0.0, 1.0]`) for:
      * Nominal 80 nits (`1.0 scRGB`)
      * Capture SDR Reference White (`sdr_white_nits`, e.g. `200.0` nits)
      * Target HDR Output Peak / Headroom (`sdr_white_nits * max_headroom`)
  - Summary radiometric metrics:
      * Mean luminance (nits), Peak luminance (nits), Peak channel (nits)
      * Percentiles (`P50`, `P90`, `P99` in nits)
      * Count and percentage of pixels above SDR reference white (`> sdr_white_nits`)
      * Count and percentage of pixels hard-clipped at the current tone-mapped SDR output
  - Region-of-interest (`ROI`) scope evaluation `(x, y, w, h)` in addition to full-frame analysis.
  - Toggleable diagnostic **SDR Clipping Warning Overlay** that distinguishes genuinely saturated
    output pixels (`post_tone_map >= 0.996` full-white clip or single-channel gamut clip) from
    highlights that were smoothly compressed by the active tone-mapping curve.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Dict, Optional, Sequence, Tuple

import numpy as np

from .color_science import (
    DEFAULT_SDR_WHITE_SCALE,
    REC709_LUMA_WEIGHTS,
    SCRGB_NOMINAL_UNIT_NITS,
    compute_scrgb_luminance,
    evaluate_tone_map_linear,
    sanitize_scrgb_buffer,
)
from .document import HdrCaptureDocument, ToneMapParameters


SCOPE_MIN_NITS: float = 0.1
SCOPE_MAX_NITS: float = 10000.0
DEFAULT_SCOPE_BINS: int = 64

# Thresholds in post-tone-mapped linear [0, 1] SDR output space:
# Pixels that were smoothly rolled off below 0.996 retain tonal gradient and are NOT flagged as clipped.
OUTPUT_FULL_CLIP_LINEAR_THRESHOLD: float = 0.9965
OUTPUT_CHANNEL_CLIP_LINEAR_THRESHOLD: float = 0.9985
OUTPUT_CHANNEL_SPREAD_MIN_FOR_GAMUT_CLIP: float = 0.06


def nits_to_log_scope_norm(
    nits: float,
    *,
    min_nits: float = SCOPE_MIN_NITS,
    max_nits: float = SCOPE_MAX_NITS,
) -> float:
    """Maps a luminance value in nits onto `[0.0, 1.0]` along the logarithmic scope axis."""
    lo_log = math.log10(max(1e-4, float(min_nits)))
    hi_log = math.log10(max(float(min_nits) * 10.0, float(max_nits)))
    clamped = max(float(min_nits), min(float(max_nits), float(nits)))
    return float((math.log10(clamped) - lo_log) / max(hi_log - lo_log, 1e-6))


@dataclass(frozen=True)
class SdrClippingOverlayResult:
    """
    Diagnostic SDR clipping analysis for the current tone-mapping parameters.
    Separates full-luminance hard clipping from single-channel gamut saturation.
    """
    width: int
    height: int
    total_pixels: int
    full_white_clipped_pixels: int
    channel_only_clipped_pixels: int
    total_clipped_pixels: int
    percent_clipped: float
    full_clip_mask: np.ndarray        # bool (H, W)
    channel_clip_mask: np.ndarray     # bool (H, W)
    combined_clip_mask: np.ndarray    # bool (H, W)

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "width": int(self.width),
            "height": int(self.height),
            "total_pixels": int(self.total_pixels),
            "full_white_clipped_pixels": int(self.full_white_clipped_pixels),
            "channel_only_clipped_pixels": int(self.channel_only_clipped_pixels),
            "total_clipped_pixels": int(self.total_clipped_pixels),
            "percent_clipped": round(float(self.percent_clipped), 4),
        }


@dataclass(frozen=True)
class HdrScopeAnalysis:
    """
    Complete real-time HDR Luminance & Nits Scope readout for either a full capture or an ROI.
    """
    has_hdr_data: bool
    status_message: str
    width: int
    height: int
    total_pixels: int
    roi: Optional[Tuple[int, int, int, int]]
    min_nits_axis: float
    max_nits_axis: float
    num_bins: int
    bin_centers_nits: Tuple[float, ...]
    luma_hist_counts: Tuple[int, ...]
    luma_hist_norm: Tuple[float, ...]
    r_hist_norm: Tuple[float, ...]
    g_hist_norm: Tuple[float, ...]
    b_hist_norm: Tuple[float, ...]
    mean_luma_nits: float
    max_luma_nits: float
    max_channel_nits: float
    p50_luma_nits: float
    p90_luma_nits: float
    p99_luma_nits: float
    sdr_white_nits: float
    target_peak_nits: float
    nominal_80_nits_marker_norm: float
    sdr_white_marker_norm: float
    target_peak_marker_norm: float
    pixels_above_sdr_white: int
    percent_above_sdr_white: float
    pixels_clipped_at_output: int
    percent_clipped_at_output: float
    full_white_clipped_pixels: int
    channel_only_clipped_pixels: int
    display_peak_nits: Optional[float] = None
    display_peak_source: str = "estimated"
    display_peak_marker_norm: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["mean_luma_nits"] = round(float(self.mean_luma_nits), 2)
        d["max_luma_nits"] = round(float(self.max_luma_nits), 2)
        d["max_channel_nits"] = round(float(self.max_channel_nits), 2)
        d["p50_luma_nits"] = round(float(self.p50_luma_nits), 2)
        d["p90_luma_nits"] = round(float(self.p90_luma_nits), 2)
        d["p99_luma_nits"] = round(float(self.p99_luma_nits), 2)
        d["percent_above_sdr_white"] = round(float(self.percent_above_sdr_white), 4)
        d["percent_clipped_at_output"] = round(float(self.percent_clipped_at_output), 4)
        return d

    @classmethod
    def empty(
        cls,
        *,
        status_message: str = "SDR-only capture — floating-point HDR nits scope unavailable.",
        sdr_white_nits: float = 200.0,
        target_peak_nits: float = 1200.0,
        num_bins: int = DEFAULT_SCOPE_BINS,
        display_peak_nits: Optional[float] = None,
        display_peak_source: str = "estimated",
    ) -> "HdrScopeAnalysis":
        bins = max(8, int(num_bins))
        zeros_i = tuple(0 for _ in range(bins))
        zeros_f = tuple(0.0 for _ in range(bins))
        edges_log = np.linspace(
            math.log10(SCOPE_MIN_NITS), math.log10(SCOPE_MAX_NITS), bins + 1
        )
        centers = tuple(
            float(round(10.0 ** (0.5 * (edges_log[i] + edges_log[i + 1])), 3))
            for i in range(bins)
        )
        return cls(
            has_hdr_data=False,
            status_message=status_message,
            width=0,
            height=0,
            total_pixels=0,
            roi=None,
            min_nits_axis=SCOPE_MIN_NITS,
            max_nits_axis=SCOPE_MAX_NITS,
            num_bins=bins,
            bin_centers_nits=centers,
            luma_hist_counts=zeros_i,
            luma_hist_norm=zeros_f,
            r_hist_norm=zeros_f,
            g_hist_norm=zeros_f,
            b_hist_norm=zeros_f,
            mean_luma_nits=0.0,
            max_luma_nits=0.0,
            max_channel_nits=0.0,
            p50_luma_nits=0.0,
            p90_luma_nits=0.0,
            p99_luma_nits=0.0,
            sdr_white_nits=float(sdr_white_nits),
            target_peak_nits=float(target_peak_nits),
            nominal_80_nits_marker_norm=nits_to_log_scope_norm(SCRGB_NOMINAL_UNIT_NITS),
            sdr_white_marker_norm=nits_to_log_scope_norm(sdr_white_nits),
            target_peak_marker_norm=nits_to_log_scope_norm(target_peak_nits),
            pixels_above_sdr_white=0,
            percent_above_sdr_white=0.0,
            pixels_clipped_at_output=0,
            percent_clipped_at_output=0.0,
            full_white_clipped_pixels=0,
            channel_only_clipped_pixels=0,
            display_peak_nits=float(display_peak_nits) if display_peak_nits is not None and display_peak_nits > 0 else None,
            display_peak_source=str(display_peak_source or "estimated"),
            display_peak_marker_norm=(
                nits_to_log_scope_norm(float(display_peak_nits))
                if display_peak_nits is not None and display_peak_nits > 0
                else None
            ),
        )


def _slice_roi(
    scrgb_rgb: np.ndarray,
    roi: Optional[Tuple[int, int, int, int]],
) -> Tuple[np.ndarray, Optional[Tuple[int, int, int, int]]]:
    h, w = int(scrgb_rgb.shape[0]), int(scrgb_rgb.shape[1])
    if roi is None:
        return scrgb_rgb[:, :, :3], None
    rx, ry, rw, rh = roi
    x0 = max(0, min(w - 1, int(rx)))
    y0 = max(0, min(h - 1, int(ry)))
    x1 = max(x0 + 1, min(w, x0 + max(1, int(rw))))
    y1 = max(y0 + 1, min(h, y0 + max(1, int(rh))))
    norm_roi = (x0, y0, x1 - x0, y1 - y0)
    return scrgb_rgb[y0:y1, x0:x1, :3], norm_roi


def compute_sdr_clipping_overlay(
    scrgb_rgb: np.ndarray,
    params: Optional[ToneMapParameters] = None,
    *,
    full_clip_threshold: float = OUTPUT_FULL_CLIP_LINEAR_THRESHOLD,
    channel_clip_threshold: float = OUTPUT_CHANNEL_CLIP_LINEAR_THRESHOLD,
    precomputed_lin_sdr: Optional[np.ndarray] = None,
) -> SdrClippingOverlayResult:
    """
    Evaluates the post-tone-mapped linear SDR output (`[0.0, 1.0]`) for `scrgb_rgb` under `params`
    and identifies pixels that will genuinely hard-clip or lose channel detail in the SDR output:
      - `full_clip_mask`: Post-tone-mapped linear luminance `>= full_clip_threshold` (`0.9965`),
        meaning the pixel is crushed against peak SDR white (`255, 255, 255`) with zero remaining
        highlight roll-off slope.
      - `channel_clip_mask`: At least one RGB channel hits `>= channel_clip_threshold` (`0.9985`)
        while channel spread `max_ch - min_ch >= 0.06` and full luminance is not yet clipped
        (identifying neon/single-channel gamut saturation).
    Pixels above `80` or `200` nits that were smoothly compressed into `< 0.9965` by the active
    tone-mapping curve are NOT marked as clipped.
    """
    eff_params = (params or ToneMapParameters()).clamped()
    if precomputed_lin_sdr is not None and precomputed_lin_sdr.shape[:2] == scrgb_rgb.shape[:2]:
        lin_sdr = precomputed_lin_sdr
    else:
        lin_sdr = evaluate_tone_map_linear(
            scrgb_rgb,
            white_scale=eff_params.white_scale,
            mode=eff_params.mode,
            knee_start=eff_params.knee_start,
            max_headroom=eff_params.max_headroom,
            auto_hdr_gamma22_fix=eff_params.auto_hdr_gamma22_fix,
            exposure_ev=eff_params.exposure_ev,
            contrast=eff_params.contrast,
            midtone_balance=eff_params.midtone_balance,
            saturation=eff_params.saturation,
            highlight_desaturation=eff_params.highlight_desaturation,
            highlights=eff_params.highlights,
            shadows=eff_params.shadows,
        )
    h, w = int(lin_sdr.shape[0]), int(lin_sdr.shape[1])
    total_px = max(1, h * w)

    w_r, w_g, w_b = REC709_LUMA_WEIGHTS
    post_luma = w_r * lin_sdr[..., 0] + w_g * lin_sdr[..., 1] + w_b * lin_sdr[..., 2]
    max_ch = np.maximum(lin_sdr[..., 0], np.maximum(lin_sdr[..., 1], lin_sdr[..., 2]))
    min_ch = np.minimum(lin_sdr[..., 0], np.minimum(lin_sdr[..., 1], lin_sdr[..., 2]))

    full_clip = (post_luma >= float(full_clip_threshold)) | (min_ch >= float(full_clip_threshold))
    chan_clip = (
        (~full_clip)
        & (max_ch >= float(channel_clip_threshold))
        & ((max_ch - min_ch) >= OUTPUT_CHANNEL_SPREAD_MIN_FOR_GAMUT_CLIP)
    )
    combined = full_clip | chan_clip

    full_count = int(np.count_nonzero(full_clip))
    chan_count = int(np.count_nonzero(chan_clip))
    total_clip = full_count + chan_count
    pct = (100.0 * float(total_clip)) / float(total_px)

    return SdrClippingOverlayResult(
        width=w,
        height=h,
        total_pixels=total_px,
        full_white_clipped_pixels=full_count,
        channel_only_clipped_pixels=chan_count,
        total_clipped_pixels=total_clip,
        percent_clipped=pct,
        full_clip_mask=full_clip,
        channel_clip_mask=chan_clip,
        combined_clip_mask=combined,
    )


def apply_sdr_clipping_overlay_to_preview(
    sdr_preview_u8: np.ndarray,
    clipping: SdrClippingOverlayResult,
    *,
    full_clip_color: Tuple[int, int, int] = (255, 38, 108),
    channel_clip_color: Tuple[int, int, int] = (255, 196, 0),
    opacity: float = 0.78,
) -> np.ndarray:
    """
    Blends the diagnostic SDR Clipping Warning Overlay onto a copy of `sdr_preview_u8` (`uint8` RGB)
    for display in the HDR Studio viewport. Never mutates `sdr_preview_u8` in-place.
    """
    out = np.array(sdr_preview_u8[:, :, :3], dtype=np.uint8, copy=True)
    alpha = float(np.clip(opacity, 0.1, 1.0))
    inv_a = 1.0 - alpha

    if clipping.full_white_clipped_pixels > 0:
        fc = np.array(full_clip_color, dtype=np.float32)
        m = clipping.full_clip_mask
        out[m] = np.clip(out[m].astype(np.float32) * inv_a + fc * alpha + 0.5, 0.0, 255.0).astype(
            np.uint8
        )

    if clipping.channel_only_clipped_pixels > 0:
        cc = np.array(channel_clip_color, dtype=np.float32)
        m2 = clipping.channel_clip_mask
        out[m2] = np.clip(out[m2].astype(np.float32) * inv_a + cc * alpha + 0.5, 0.0, 255.0).astype(
            np.uint8
        )

    return out


def compute_hdr_scope_analysis(
    scrgb_rgb: Optional[np.ndarray],
    params: Optional[ToneMapParameters] = None,
    *,
    roi: Optional[Tuple[int, int, int, int]] = None,
    num_bins: int = DEFAULT_SCOPE_BINS,
    min_nits: float = SCOPE_MIN_NITS,
    max_nits: float = SCOPE_MAX_NITS,
    compute_rgb_histograms: bool = True,
    display_peak_nits: Optional[float] = None,
    display_peak_source: str = "estimated",
    precomputed_lin_sdr: Optional[np.ndarray] = None,
) -> HdrScopeAnalysis:
    """
    Computes the real-time Linear-scRGB Luminance & RGB Nits Histogram, percentiles,
    SDR reference white markers, and post-tone-map SDR clipping statistics for `scrgb_rgb`
    (or the sub-region `roi = (x, y, w, h)`).
    """
    eff_params = (params or ToneMapParameters()).clamped()
    sdr_white_nits = eff_params.sdr_white_nits
    target_peak_nits = eff_params.target_peak_nits

    if scrgb_rgb is None or not isinstance(scrgb_rgb, np.ndarray) or scrgb_rgb.dtype.kind != "f":
        return HdrScopeAnalysis.empty(
            sdr_white_nits=sdr_white_nits,
            target_peak_nits=target_peak_nits,
            num_bins=num_bins,
            display_peak_nits=display_peak_nits,
            display_peak_source=display_peak_source,
        )

    clean_f32, _ = sanitize_scrgb_buffer(
        scrgb_rgb, preserve_wide_gamut_negatives=True, target_dtype=np.float32
    )
    sub_rgb, norm_roi = _slice_roi(clean_f32, roi)
    h, w = int(sub_rgb.shape[0]), int(sub_rgb.shape[1])
    total_px = max(1, h * w)

    luma_scrgb = np.maximum(compute_scrgb_luminance(sub_rgb), 0.0)
    luma_nits = luma_scrgb * np.float32(SCRGB_NOMINAL_UNIT_NITS)
    max_ch_scrgb = np.maximum(np.maximum(sub_rgb[..., 0], np.maximum(sub_rgb[..., 1], sub_rgb[..., 2])), 0.0)
    max_ch_nits = max_ch_scrgb * np.float32(SCRGB_NOMINAL_UNIT_NITS)

    mean_luma_nits = float(np.mean(luma_nits))
    max_luma_nits = float(np.max(luma_nits))
    peak_channel_nits = float(np.max(max_ch_nits))

    p50, p90, p99 = np.percentile(luma_nits, [50.0, 90.0, 99.0])

    # Pixels exceeding capture SDR reference white in source HDR buffer
    above_sdr_count = int(np.count_nonzero(max_ch_nits > (sdr_white_nits + 0.08)))
    pct_above_sdr = (100.0 * float(above_sdr_count)) / float(total_px)

    # Log10 histogram across [min_nits, max_nits]
    bins = max(8, int(num_bins))
    lo_log = math.log10(max(1e-4, float(min_nits)))
    hi_log = math.log10(max(float(min_nits) * 10.0, float(max_nits)))
    edges_log = np.linspace(lo_log, hi_log, bins + 1, dtype=np.float32)
    centers_nits = tuple(
        float(round(10.0 ** (0.5 * float(edges_log[i] + edges_log[i + 1])), 3))
        for i in range(bins)
    )

    luma_clamped_log = np.log10(np.clip(luma_nits, float(min_nits), float(max_nits)))
    counts_luma, _ = np.histogram(luma_clamped_log, bins=edges_log)
    max_count = max(1, int(np.max(counts_luma)))
    luma_norm = tuple(float(c) / float(max_count) for c in counts_luma)

    if compute_rgb_histograms:
        r_nits_log = np.log10(
            np.clip(np.maximum(sub_rgb[..., 0], 0.0) * SCRGB_NOMINAL_UNIT_NITS, float(min_nits), float(max_nits))
        )
        g_nits_log = np.log10(
            np.clip(np.maximum(sub_rgb[..., 1], 0.0) * SCRGB_NOMINAL_UNIT_NITS, float(min_nits), float(max_nits))
        )
        b_nits_log = np.log10(
            np.clip(np.maximum(sub_rgb[..., 2], 0.0) * SCRGB_NOMINAL_UNIT_NITS, float(min_nits), float(max_nits))
        )
        c_r, _ = np.histogram(r_nits_log, bins=edges_log)
        c_g, _ = np.histogram(g_nits_log, bins=edges_log)
        c_b, _ = np.histogram(b_nits_log, bins=edges_log)
        max_rgb = max(1, int(max(np.max(c_r), np.max(c_g), np.max(c_b))))
        r_norm = tuple(float(c) / float(max_rgb) for c in c_r)
        g_norm = tuple(float(c) / float(max_rgb) for c in c_g)
        b_norm = tuple(float(c) / float(max_rgb) for c in c_b)
    else:
        zeros_f = tuple(0.0 for _ in range(bins))
        r_norm, g_norm, b_norm = zeros_f, zeros_f, zeros_f

    # Post-tone-map SDR clipping evaluation on the same region
    sub_lin = None
    if precomputed_lin_sdr is not None:
        if norm_roi is not None:
            rx0, ry0, rw0, rh0 = norm_roi
            sub_lin = precomputed_lin_sdr[ry0:ry0 + rh0, rx0:rx0 + rw0, :3]
        else:
            sub_lin = precomputed_lin_sdr
    clip_res = compute_sdr_clipping_overlay(sub_rgb, eff_params, precomputed_lin_sdr=sub_lin)

    status = (
        f"HDR Linear scRGB ({w}x{h}{' ROI' if norm_roi else ''}) | "
        f"Image Peak Luma {max_luma_nits:.0f} nits | Max RGB {peak_channel_nits:.0f} nits | "
        f">{sdr_white_nits:.0f} nits: {pct_above_sdr:.1f}% | "
        f"SDR Output Clipped: {clip_res.percent_clipped:.1f}%"
    )

    return HdrScopeAnalysis(
        has_hdr_data=True,
        status_message=status,
        width=w,
        height=h,
        total_pixels=total_px,
        roi=norm_roi,
        min_nits_axis=float(min_nits),
        max_nits_axis=float(max_nits),
        num_bins=bins,
        bin_centers_nits=centers_nits,
        luma_hist_counts=tuple(int(c) for c in counts_luma),
        luma_hist_norm=luma_norm,
        r_hist_norm=r_norm,
        g_hist_norm=g_norm,
        b_hist_norm=b_norm,
        mean_luma_nits=mean_luma_nits,
        max_luma_nits=max_luma_nits,
        max_channel_nits=peak_channel_nits,
        p50_luma_nits=float(p50),
        p90_luma_nits=float(p90),
        p99_luma_nits=float(p99),
        sdr_white_nits=sdr_white_nits,
        target_peak_nits=target_peak_nits,
        nominal_80_nits_marker_norm=nits_to_log_scope_norm(
            SCRGB_NOMINAL_UNIT_NITS, min_nits=min_nits, max_nits=max_nits
        ),
        sdr_white_marker_norm=nits_to_log_scope_norm(
            sdr_white_nits, min_nits=min_nits, max_nits=max_nits
        ),
        target_peak_marker_norm=nits_to_log_scope_norm(
            target_peak_nits, min_nits=min_nits, max_nits=max_nits
        ),
        pixels_above_sdr_white=above_sdr_count,
        percent_above_sdr_white=pct_above_sdr,
        pixels_clipped_at_output=clip_res.total_clipped_pixels,
        percent_clipped_at_output=clip_res.percent_clipped,
        full_white_clipped_pixels=clip_res.full_white_clipped_pixels,
        channel_only_clipped_pixels=clip_res.channel_only_clipped_pixels,
        display_peak_nits=(
            float(display_peak_nits)
            if display_peak_nits is not None and float(display_peak_nits) > 0
            else None
        ),
        display_peak_source=str(display_peak_source or "estimated"),
        display_peak_marker_norm=(
            nits_to_log_scope_norm(float(display_peak_nits), min_nits=min_nits, max_nits=max_nits)
            if display_peak_nits is not None and float(display_peak_nits) > 0
            else None
        ),
    )


def analyze_document_scopes(
    doc: Optional[HdrCaptureDocument],
    params: Optional[ToneMapParameters] = None,
    *,
    roi: Optional[Tuple[int, int, int, int]] = None,
    num_bins: int = DEFAULT_SCOPE_BINS,
) -> HdrScopeAnalysis:
    """Convenience wrapper computing `HdrScopeAnalysis` directly from an `HdrCaptureDocument`."""
    if doc is None or not doc.can_export_genuine_hdr or doc.linear_rgb is None:
        eff_p = (params or (doc.tone_map_params if doc is not None else ToneMapParameters())).clamped()
        return HdrScopeAnalysis.empty(
            sdr_white_nits=eff_p.sdr_white_nits,
            target_peak_nits=eff_p.target_peak_nits,
            num_bins=num_bins,
        )
    return compute_hdr_scope_analysis(
        doc.linear_rgb,
        params or doc.tone_map_params,
        roi=roi,
        num_bins=num_bins,
    )
