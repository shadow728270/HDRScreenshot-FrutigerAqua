"""
Prismwake v0.3.0 (`HDR Studio`) — Per-Monitor HDR Display Profiles & Dynamic Topology (`hdrstudio.monitor_profiles`)
====================================================================================================================
Implements per-monitor HDR display identification, luminance calibration/override persistence,
and resilient handling of dynamic multi-monitor display topology changes:
  - Hardware-First Stable Monitor Identification (`build_stable_monitor_id`):
      * Prioritizes EDID/device path digest (`mon_edid_<hash>`) and Adapter LUID + Target ID
        (`mon_luid_<high><low>_<target>`) ahead of mutable `\\\\.\\DISPLAYn` numbers or virtual
        bounds so monitor profiles survive primary-monitor switches, unplug/replug events, and
        coordinate changes.
  - Explicit Provenance Labeling (`luminance_source`):
      * Clearly distinguishes `"windows_reported"`, `"estimated"`, and `"manual_override"` values
        for both SDR reference white (nits) and display peak luminance (nits) in data models and UI.
  - Dynamic Display Topology Resilience (`refresh_display_topology`):
      * Cleanly handles monitor connect/disconnect, HDR on/off toggling, primary monitor changes,
        DPI scaling changes (`100%`, `125%`, `150%`, `175%`, `200%`), and negative multi-monitor
        virtual coordinates (`x < 0` or `y < 0`) while keeping any already-captured
        `HdrCaptureDocument`'s `monitor_profile_snapshot` immutable and authoritative.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .color_science import (
    DEFAULT_SDR_WHITE_NITS,
    DEFAULT_SDR_WHITE_SCALE,
    HdrValidationError,
    MAX_SDR_WHITE_NITS,
    MIN_SDR_WHITE_NITS,
    SCRGB_NOMINAL_UNIT_NITS,
)


MONITOR_PROFILES_SCHEMA_VERSION: int = 1
MIN_MANUAL_PEAK_NITS: float = 100.0
MAX_MANUAL_PEAK_NITS: float = 10000.0
MIN_WINDOWS_REPORTED_PEAK_NITS: float = 100.0
MAX_WINDOWS_REPORTED_PEAK_NITS: float = 10000.0
MIN_WINDOWS_FULL_FRAME_NITS: float = 50.0
MAX_WINDOWS_FULL_FRAME_NITS: float = 10000.0
MIN_MATCH_DISPLAY_HEADROOM: float = 1.20
MAX_MATCH_DISPLAY_HEADROOM: float = 25.0
DEFAULT_ESTIMATED_HDR_PEAK_NITS: float = 1000.0
DEFAULT_ESTIMATED_SDR_PEAK_NITS: float = 100.0

VALID_LUMINANCE_SOURCES: Tuple[str, ...] = (
    "windows_reported",
    "estimated",
    "manual_override",
)


def validate_windows_reported_peak_nits(
    value: Any, *, hdr_enabled: bool = True
) -> Optional[float]:
    """
    Validates an OS-reported HDR display peak luminance value (e.g., IDXGIOutput6::GetDesc1 MaxLuminance).
    Rejects None, booleans, non-numeric values, NaN/Inf, <= 0, out-of-range values (< 100 or > 10000 nits),
    and returns None whenever HDR is disabled on the display.
    """
    if not hdr_enabled or value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    if f < MIN_WINDOWS_REPORTED_PEAK_NITS or f > MAX_WINDOWS_REPORTED_PEAK_NITS:
        return None
    return f


def validate_windows_reported_full_frame_nits(
    value: Any, *, hdr_enabled: bool = True
) -> Optional[float]:
    """Validates OS-reported MaxFullFrameLuminance (50..10000 nits, HDR enabled only)."""
    if not hdr_enabled or value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    if f < MIN_WINDOWS_FULL_FRAME_NITS or f > MAX_WINDOWS_FULL_FRAME_NITS:
        return None
    return f


def validate_windows_reported_min_luminance_nits(
    value: Any, *, hdr_enabled: bool = True
) -> Optional[float]:
    """Validates OS-reported MinLuminance (0..50 nits, finite, HDR enabled only)."""
    if not hdr_enabled or value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f < 0.0 or f > 50.0:
        return None
    return f


def build_stable_monitor_id(
    *,
    gdi_device_name: str = "",
    adapter_description: str = "",
    adapter_luid_high: int = 0,
    adapter_luid_low: int = 0,
    target_id: int = 0,
    device_path: str = "",
    virtual_rect: Tuple[int, int, int, int] = (0, 0, 1920, 1080),
) -> str:
    """
    Constructs a deterministic hardware-first monitor identifier:
      1. If `device_path` (EDID / DisplayConfig target path) is available, uses `mon_edid_<sha256[:12]>`
         (independent of mutable `DISPLAY1`/`DISPLAY2` numbering).
      2. If `adapter_luid` + `target_id` are non-zero, uses `mon_luid_<high><low>_<target_id>`
         (independent of mutable `DISPLAY1`/`DISPLAY2` numbering or virtual bounds).
      3. Otherwise falls back to `gdi_device_name` + adapter digest or virtual bounds.
    """
    clean_path = str(device_path or "").strip()
    if clean_path:
        path_digest = hashlib.sha256(clean_path.lower().encode("utf-8")).hexdigest()[:12]
        return f"mon_edid_{path_digest}"

    if adapter_luid_high != 0 or adapter_luid_low != 0 or target_id != 0:
        luid_hex = f"{adapter_luid_high & 0xFFFFFFFF:08x}{adapter_luid_low & 0xFFFFFFFF:08x}_{target_id}"
        return f"mon_luid_{luid_hex}"

    clean_gdi = (
        str(gdi_device_name or "")
        .strip()
        .upper()
        .replace("\\", "")
        .replace(".", "")
        or "DISPLAY_PRIMARY"
    )
    clean_adapter = str(adapter_description or "").strip()
    if clean_adapter:
        ad_digest = hashlib.sha256(clean_adapter.lower().encode("utf-8")).hexdigest()[:8]
        return f"mon_{clean_gdi}_{ad_digest}"
    vx, vy, vw, vh = (int(virtual_rect[0]), int(virtual_rect[1]), int(virtual_rect[2]), int(virtual_rect[3]))
    return f"mon_{clean_gdi}_{vw}x{vh}_{vx}_{vy}"


@dataclass(frozen=True)
class MonitorHdrProfile:
    """
    Persistent per-monitor HDR & color calibration profile with explicit provenance labels
    distinguishing Windows-reported, Estimated, and Manual Override values.
    """
    monitor_id: str
    friendly_name: str
    gdi_device_name: str = "\\\\.\\DISPLAY1"
    adapter_description: str = ""
    virtual_rect: Tuple[int, int, int, int] = (0, 0, 1920, 1080)
    dpi_scale: float = 1.0
    rotation_degrees: int = 0
    is_primary: bool = True
    is_connected: bool = True
    hdr_enabled: bool = True
    windows_reported_sdr_white_nits: Optional[float] = 200.0
    windows_reported_peak_nits: Optional[float] = None
    windows_reported_max_full_frame_nits: Optional[float] = None
    windows_reported_min_luminance_nits: Optional[float] = None
    dxgi_color_space: Optional[int] = None
    dxgi_bits_per_color: Optional[int] = None
    estimated_peak_nits: float = DEFAULT_ESTIMATED_HDR_PEAK_NITS
    manual_peak_nits_override: Optional[float] = None
    manual_sdr_white_nits_override: Optional[float] = None
    default_studio_preset_id: str = "natural_balanced"
    default_sdr_export_preset_id: str = "natural_balanced"
    default_annotation_white_nits: Optional[float] = None
    adapter_luid_high: int = 0
    adapter_luid_low: int = 0
    target_id: int = 0
    device_path_hash: str = ""
    edid_manufacture_id: int = 0
    edid_product_code_id: int = 0
    last_validated_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    schema_version: int = MONITOR_PROFILES_SCHEMA_VERSION

    @property
    def effective_sdr_white_nits(self) -> float:
        if self.manual_sdr_white_nits_override is not None:
            return float(
                max(MIN_SDR_WHITE_NITS, min(MAX_SDR_WHITE_NITS, self.manual_sdr_white_nits_override))
            )
        if self.windows_reported_sdr_white_nits is not None and self.windows_reported_sdr_white_nits > 0:
            return float(
                max(MIN_SDR_WHITE_NITS, min(MAX_SDR_WHITE_NITS, self.windows_reported_sdr_white_nits))
            )
        return DEFAULT_SDR_WHITE_NITS

    @property
    def effective_white_scale(self) -> float:
        return self.effective_sdr_white_nits / SCRGB_NOMINAL_UNIT_NITS

    @property
    def sdr_white_luminance_source(self) -> str:
        if self.manual_sdr_white_nits_override is not None:
            return "manual_override"
        if self.windows_reported_sdr_white_nits is not None and self.windows_reported_sdr_white_nits > 0:
            return "windows_reported"
        return "estimated"

    @property
    def sdr_white_luminance_badge(self) -> str:
        src = self.sdr_white_luminance_source
        label = (
            "Manual Override"
            if src == "manual_override"
            else ("Windows Reported" if src == "windows_reported" else "Estimated Default")
        )
        return f"{self.effective_sdr_white_nits:.0f} nits ({label})"

    @property
    def effective_peak_nits(self) -> float:
        if self.manual_peak_nits_override is not None:
            return float(
                max(MIN_MANUAL_PEAK_NITS, min(MAX_MANUAL_PEAK_NITS, self.manual_peak_nits_override))
            )
        valid_os_peak = validate_windows_reported_peak_nits(
            self.windows_reported_peak_nits, hdr_enabled=self.hdr_enabled
        )
        if valid_os_peak is not None:
            return float(valid_os_peak)
        if not self.hdr_enabled:
            return DEFAULT_ESTIMATED_SDR_PEAK_NITS
        return float(max(MIN_MANUAL_PEAK_NITS, min(MAX_MANUAL_PEAK_NITS, self.estimated_peak_nits)))

    @property
    def peak_luminance_source(self) -> str:
        if self.manual_peak_nits_override is not None:
            return "manual_override"
        if validate_windows_reported_peak_nits(
            self.windows_reported_peak_nits, hdr_enabled=self.hdr_enabled
        ) is not None:
            return "windows_reported"
        return "estimated"

    @property
    def peak_luminance_badge(self) -> str:
        src = self.peak_luminance_source
        label = (
            "Manual Override"
            if src == "manual_override"
            else ("Windows Reported" if src == "windows_reported" else "Estimated")
        )
        return f"{self.effective_peak_nits:.0f} nits ({label})"

    def compute_matched_headroom(
        self,
        active_sdr_white_nits: Optional[float] = None,
        *,
        min_headroom: float = MIN_MATCH_DISPLAY_HEADROOM,
        max_headroom: float = MAX_MATCH_DISPLAY_HEADROOM,
    ) -> Tuple[float, float, bool]:
        """
        Computes the opt-in "Match display peak" headroom ratio:
            raw_ratio = effective_display_peak_nits / active_sdr_paper_white_nits
        Returns `(clamped_ratio, raw_ratio, was_clamped)` keeping full internal precision
        while clamping to the supported tone-map headroom range `[1.20, 25.0]`.
        """
        if active_sdr_white_nits is not None and isinstance(active_sdr_white_nits, (int, float)) and math.isfinite(float(active_sdr_white_nits)):
            sdr_w = float(max(MIN_SDR_WHITE_NITS, min(MAX_SDR_WHITE_NITS, float(active_sdr_white_nits))))
        else:
            sdr_w = float(self.effective_sdr_white_nits)
        raw_ratio = float(self.effective_peak_nits) / max(sdr_w, 1.0)
        lo = float(min_headroom)
        hi = float(max_headroom)
        clamped = float(max(lo, min(hi, raw_ratio)))
        was_clamped = (raw_ratio < lo - 1e-6) or (raw_ratio > hi + 1e-6)
        return clamped, raw_ratio, was_clamped

    @property
    def effective_max_headroom(self) -> float:
        clamped, _raw, _was_clamped = self.compute_matched_headroom()
        return clamped

    def to_snapshot_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "monitor_id": str(self.monitor_id),
            "friendly_name": str(self.friendly_name),
            "gdi_device_name": str(self.gdi_device_name),
            "adapter_description": str(self.adapter_description),
            "virtual_rect": [int(v) for v in self.virtual_rect],
            "dpi_scale": round(float(self.dpi_scale), 4),
            "rotation_degrees": int(self.rotation_degrees),
            "is_primary": bool(self.is_primary),
            "is_connected": bool(self.is_connected),
            "hdr_enabled": bool(self.hdr_enabled),
            "windows_reported_sdr_white_nits": (
                round(float(self.windows_reported_sdr_white_nits), 2)
                if self.windows_reported_sdr_white_nits is not None
                else None
            ),
            "windows_reported_peak_nits": (
                round(float(self.windows_reported_peak_nits), 2)
                if self.windows_reported_peak_nits is not None
                else None
            ),
            "windows_reported_max_full_frame_nits": (
                round(float(self.windows_reported_max_full_frame_nits), 2)
                if self.windows_reported_max_full_frame_nits is not None
                else None
            ),
            "windows_reported_min_luminance_nits": (
                round(float(self.windows_reported_min_luminance_nits), 4)
                if self.windows_reported_min_luminance_nits is not None
                else None
            ),
            "dxgi_color_space": (
                int(self.dxgi_color_space)
                if self.dxgi_color_space is not None
                else None
            ),
            "dxgi_bits_per_color": (
                int(self.dxgi_bits_per_color)
                if self.dxgi_bits_per_color is not None
                else None
            ),
            "estimated_peak_nits": round(float(self.estimated_peak_nits), 2),
            "manual_peak_nits_override": (
                round(float(self.manual_peak_nits_override), 2)
                if self.manual_peak_nits_override is not None
                else None
            ),
            "manual_sdr_white_nits_override": (
                round(float(self.manual_sdr_white_nits_override), 2)
                if self.manual_sdr_white_nits_override is not None
                else None
            ),
            "effective_sdr_white_nits": round(self.effective_sdr_white_nits, 2),
            "sdr_white_luminance_source": self.sdr_white_luminance_source,
            "sdr_white_luminance_badge": self.sdr_white_luminance_badge,
            "effective_peak_nits": round(self.effective_peak_nits, 2),
            "peak_luminance_source": self.peak_luminance_source,
            "peak_luminance_badge": self.peak_luminance_badge,
            "effective_max_headroom": round(self.effective_max_headroom, 4),
            "default_studio_preset_id": str(self.default_studio_preset_id),
            "default_sdr_export_preset_id": str(self.default_sdr_export_preset_id),
            "default_annotation_white_nits": (
                round(float(self.default_annotation_white_nits), 2)
                if self.default_annotation_white_nits is not None
                else None
            ),
            "adapter_luid_high": int(self.adapter_luid_high or 0),
            "adapter_luid_low": int(self.adapter_luid_low or 0),
            "target_id": int(self.target_id or 0),
            "device_path_hash": str(self.device_path_hash or ""),
            "edid_manufacture_id": int(self.edid_manufacture_id or 0),
            "edid_product_code_id": int(self.edid_product_code_id or 0),
            "last_validated_utc": str(self.last_validated_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MonitorHdrProfile":
        if not isinstance(data, Mapping):
            raise HdrValidationError("MonitorHdrProfile entry must be a mapping.")
        mon_id = str(data.get("monitor_id") or "").strip()
        if not mon_id:
            raise HdrValidationError("MonitorHdrProfile requires a non-empty 'monitor_id'.")
        vrect_raw = data.get("virtual_rect", [0, 0, 1920, 1080])
        if isinstance(vrect_raw, (list, tuple)) and len(vrect_raw) == 4:
            vrect = (int(vrect_raw[0]), int(vrect_raw[1]), int(vrect_raw[2]), int(vrect_raw[3]))
        else:
            vrect = (0, 0, 1920, 1080)

        def _opt_float(key: str, lo: float, hi: float) -> Optional[float]:
            val = data.get(key)
            if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
                return None
            f = float(val)
            if not math.isfinite(f):
                return None
            return float(max(lo, min(hi, f)))

        dpi = data.get("dpi_scale", 1.0)
        dpi_f = float(dpi) if isinstance(dpi, (int, float)) and math.isfinite(float(dpi)) and float(dpi) > 0 else 1.0

        est_peak = data.get("estimated_peak_nits", DEFAULT_ESTIMATED_HDR_PEAK_NITS)
        est_peak_f = (
            float(max(MIN_MANUAL_PEAK_NITS, min(MAX_MANUAL_PEAK_NITS, float(est_peak))))
            if isinstance(est_peak, (int, float)) and math.isfinite(float(est_peak))
            else DEFAULT_ESTIMATED_HDR_PEAK_NITS
        )

        return cls(
            monitor_id=mon_id,
            friendly_name=str(data.get("friendly_name") or mon_id).strip()[:120],
            gdi_device_name=str(data.get("gdi_device_name") or "\\\\.\\DISPLAY1").strip(),
            adapter_description=str(data.get("adapter_description") or "").strip(),
            virtual_rect=vrect,
            dpi_scale=dpi_f,
            rotation_degrees=int(data.get("rotation_degrees", 0) or 0),
            is_primary=bool(data.get("is_primary", True)),
            is_connected=bool(data.get("is_connected", True)),
            hdr_enabled=bool(data.get("hdr_enabled", True)),
            windows_reported_sdr_white_nits=_opt_float(
                "windows_reported_sdr_white_nits", MIN_SDR_WHITE_NITS, MAX_SDR_WHITE_NITS
            ),
            windows_reported_peak_nits=validate_windows_reported_peak_nits(
                data.get("windows_reported_peak_nits"),
                hdr_enabled=bool(data.get("hdr_enabled", True)),
            ),
            windows_reported_max_full_frame_nits=validate_windows_reported_full_frame_nits(
                data.get("windows_reported_max_full_frame_nits"),
                hdr_enabled=bool(data.get("hdr_enabled", True)),
            ),
            windows_reported_min_luminance_nits=validate_windows_reported_min_luminance_nits(
                data.get("windows_reported_min_luminance_nits"),
                hdr_enabled=bool(data.get("hdr_enabled", True)),
            ),
            dxgi_color_space=(
                int(data["dxgi_color_space"])
                if isinstance(data.get("dxgi_color_space"), int) and not isinstance(data.get("dxgi_color_space"), bool)
                else None
            ),
            dxgi_bits_per_color=(
                int(data["dxgi_bits_per_color"])
                if isinstance(data.get("dxgi_bits_per_color"), int) and not isinstance(data.get("dxgi_bits_per_color"), bool)
                else None
            ),
            estimated_peak_nits=est_peak_f,
            manual_peak_nits_override=_opt_float(
                "manual_peak_nits_override", MIN_MANUAL_PEAK_NITS, MAX_MANUAL_PEAK_NITS
            ),
            manual_sdr_white_nits_override=_opt_float(
                "manual_sdr_white_nits_override", MIN_SDR_WHITE_NITS, MAX_SDR_WHITE_NITS
            ),
            default_studio_preset_id=str(data.get("default_studio_preset_id") or "natural_balanced"),
            default_sdr_export_preset_id=str(
                data.get("default_sdr_export_preset_id") or "natural_balanced"
            ),
            default_annotation_white_nits=_opt_float(
                "default_annotation_white_nits", MIN_SDR_WHITE_NITS, 2000.0
            ),
            adapter_luid_high=int(data.get("adapter_luid_high", 0) or 0),
            adapter_luid_low=int(data.get("adapter_luid_low", 0) or 0),
            target_id=int(data.get("target_id", 0) or 0),
            device_path_hash=str(data.get("device_path_hash") or "").strip(),
            edid_manufacture_id=int(data.get("edid_manufacture_id", 0) or 0),
            edid_product_code_id=int(data.get("edid_product_code_id", 0) or 0),
            last_validated_utc=str(
                data.get("last_validated_utc")
                or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            ),
        )


@dataclass(frozen=True)
class DisplayTopologyChangeReport:
    """Summary of display changes detected during `MonitorProfileManager.refresh_display_topology()`."""
    connected_monitor_ids: Tuple[str, ...]
    disconnected_monitor_ids: Tuple[str, ...]
    hdr_state_changed_ids: Tuple[str, ...]
    dpi_or_bounds_changed_ids: Tuple[str, ...]
    primary_changed: bool


@dataclass(frozen=True)
class MonitorProfileChangeEvent:
    """Notification payload dispatched to `MonitorProfileManager` subscribers on profile/topology mutations."""
    reason: str
    revision: int
    changed_monitor_ids: Tuple[str, ...]
    topology_report: Optional[DisplayTopologyChangeReport] = None


class MonitorProfileManager:
    """
    Thread-safe manager for per-monitor HDR profiles and dynamic display topology updates.
    """

    def __init__(self, storage_path: Optional[Path | str] = None) -> None:
        self._lock = threading.RLock()
        self._storage_path: Optional[Path] = (
            Path(storage_path).expanduser() if storage_path is not None else None
        )
        self._profiles: Dict[str, MonitorHdrProfile] = {}
        self._subscribers: List[Callable[[MonitorProfileChangeEvent], None]] = []
        self._revision: int = 0
        self.refresh_count: int = 0
        self.last_refresh_reason: str = ""
        self.last_save_error: Optional[str] = None
        self.has_unsaved_changes: bool = False
        if self._storage_path is not None and self._storage_path.is_file():
            try:
                self.load_from_disk()
            except Exception:
                self._profiles.clear()

    @property
    def storage_path(self) -> Optional[Path]:
        return self._storage_path

    @property
    def revision(self) -> int:
        with self._lock:
            return int(self._revision)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def subscribe(
        self, callback: Callable[[MonitorProfileChangeEvent], None]
    ) -> Callable[[], None]:
        """
        Registers a listener invoked (outside `self._lock`) whenever monitor profiles or
        display topology change. Returns an idempotent unsubscribe callable.
        """
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

        def _unsub() -> None:
            self.unsubscribe(callback)

        return _unsub

    def unsubscribe(
        self, callback: Callable[[MonitorProfileChangeEvent], None]
    ) -> None:
        with self._lock:
            self._subscribers = [cb for cb in self._subscribers if cb is not callback]

    def _dispatch_change_event(
        self,
        event: MonitorProfileChangeEvent,
        callbacks: Sequence[Callable[[MonitorProfileChangeEvent], None]],
    ) -> None:
        for cb in callbacks:
            try:
                cb(event)
            except Exception:
                pass

    def list_profiles(self, *, connected_only: bool = False) -> List[MonitorHdrProfile]:
        with self._lock:
            items = list(self._profiles.values())
            if connected_only:
                items = [p for p in items if p.is_connected]
            return items

    def get_profile(self, monitor_id_or_gdi: str) -> Optional[MonitorHdrProfile]:
        key = str(monitor_id_or_gdi or "").strip()
        if not key:
            return None
        with self._lock:
            if key in self._profiles:
                return self._profiles[key]
            key_up = key.upper()
            # Prefer connected profiles when matching by GDI device name (`\\.\DISPLAY1`)
            for p in self._profiles.values():
                if p.is_connected and (
                    p.gdi_device_name.upper() == key_up or p.friendly_name.upper() == key_up
                ):
                    return p
            for p in self._profiles.values():
                if p.gdi_device_name.upper() == key_up or p.friendly_name.upper() == key_up:
                    return p
        return None

    def _commit_profile_update_locked(
        self,
        monitor_id: str,
        updated: MonitorHdrProfile,
        reason: str,
    ) -> Tuple[MonitorProfileChangeEvent, List[Callable[[MonitorProfileChangeEvent], None]]]:
        """
        Atomically updates a single profile entry and persists to disk.
        If persistence fails, rolls back both `self._profiles` and `self._revision`
        before re-raising so live manager state and subscribers never diverge.
        """
        had_prev = monitor_id in self._profiles
        prev_prof = self._profiles.get(monitor_id)
        prev_rev = self._revision
        self._profiles[monitor_id] = updated
        self._revision += 1
        try:
            self._save_if_configured()
            self.last_save_error = None
            self.has_unsaved_changes = False
        except Exception as exc:
            if had_prev and prev_prof is not None:
                self._profiles[monitor_id] = prev_prof
            else:
                self._profiles.pop(monitor_id, None)
            self._revision = prev_rev
            self.last_save_error = str(exc)
            raise
        ev = MonitorProfileChangeEvent(
            reason=reason,
            revision=self._revision,
            changed_monitor_ids=(monitor_id,),
        )
        return ev, list(self._subscribers)

    def retry_save(self) -> bool:
        """Retries persisting pending unsaved profile state to disk."""
        with self._lock:
            self._save_if_configured()
            self.last_save_error = None
            self.has_unsaved_changes = False
            return True

    def upsert_profile(self, profile: MonitorHdrProfile) -> MonitorHdrProfile:
        with self._lock:
            ev, cbs = self._commit_profile_update_locked(
                profile.monitor_id, profile, "upsert_profile"
            )
        self._dispatch_change_event(ev, cbs)
        return profile

    def set_manual_peak_nits_override(
        self,
        monitor_id_or_gdi: str,
        peak_nits: Optional[float],
    ) -> MonitorHdrProfile:
        with self._lock:
            prof = self.get_profile(monitor_id_or_gdi)
            if prof is None:
                raise HdrValidationError(f"Monitor profile {monitor_id_or_gdi!r} not found.")
            if peak_nits is None:
                clamped = None
            else:
                if isinstance(peak_nits, bool) or not isinstance(peak_nits, (int, float)) or not math.isfinite(float(peak_nits)):
                    raise HdrValidationError(f"Invalid peak_nits override: {peak_nits!r}")
                clamped = float(max(MIN_MANUAL_PEAK_NITS, min(MAX_MANUAL_PEAK_NITS, float(peak_nits))))
            updated = replace(
                prof,
                manual_peak_nits_override=clamped,
                last_validated_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            ev, cbs = self._commit_profile_update_locked(
                prof.monitor_id, updated, "manual_peak_override"
            )
        self._dispatch_change_event(ev, cbs)
        return updated

    def set_manual_sdr_white_nits_override(
        self,
        monitor_id_or_gdi: str,
        sdr_white_nits: Optional[float],
    ) -> MonitorHdrProfile:
        with self._lock:
            prof = self.get_profile(monitor_id_or_gdi)
            if prof is None:
                raise HdrValidationError(f"Monitor profile {monitor_id_or_gdi!r} not found.")
            if sdr_white_nits is None:
                clamped = None
            else:
                if (
                    isinstance(sdr_white_nits, bool)
                    or not isinstance(sdr_white_nits, (int, float))
                    or not math.isfinite(float(sdr_white_nits))
                ):
                    raise HdrValidationError(f"Invalid sdr_white_nits override: {sdr_white_nits!r}")
                clamped = float(max(MIN_SDR_WHITE_NITS, min(MAX_SDR_WHITE_NITS, float(sdr_white_nits))))
            updated = replace(
                prof,
                manual_sdr_white_nits_override=clamped,
                last_validated_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            ev, cbs = self._commit_profile_update_locked(
                prof.monitor_id, updated, "manual_sdr_white_override"
            )
        self._dispatch_change_event(ev, cbs)
        return updated

    def set_monitor_default_presets(
        self,
        monitor_id_or_gdi: str,
        *,
        default_studio_preset_id: Optional[str] = None,
        default_sdr_export_preset_id: Optional[str] = None,
    ) -> MonitorHdrProfile:
        with self._lock:
            prof = self.get_profile(monitor_id_or_gdi)
            if prof is None:
                raise HdrValidationError(f"Monitor profile {monitor_id_or_gdi!r} not found.")
            updated = replace(
                prof,
                default_studio_preset_id=(
                    str(default_studio_preset_id)
                    if default_studio_preset_id is not None
                    else prof.default_studio_preset_id
                ),
                default_sdr_export_preset_id=(
                    str(default_sdr_export_preset_id)
                    if default_sdr_export_preset_id is not None
                    else prof.default_sdr_export_preset_id
                ),
                last_validated_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            ev, cbs = self._commit_profile_update_locked(
                prof.monitor_id, updated, "default_presets_updated"
            )
        self._dispatch_change_event(ev, cbs)
        return updated

    def refresh_display_topology(
        self,
        detected_displays: Sequence[Mapping[str, Any]],
        *,
        reason: str = "topology_refresh",
    ) -> DisplayTopologyChangeReport:
        """
        Synchronizes the profile store with the currently active OS display topology while
        preserving user overrides (`manual_peak_nits_override`, `manual_sdr_white_nits_override`,
        `default_studio_preset_id`, `default_sdr_export_preset_id`).
        Matches displays by hardware identity (`device_path` EDID hash or `adapter_luid + target_id`)
        first so `DISPLAY1`/`DISPLAY2` renumbering never loses per-monitor overrides.
        """
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            self.refresh_count += 1
            self.last_refresh_reason = str(reason)
            prev_connected = {mid for mid, p in self._profiles.items() if p.is_connected}
            prev_primary = next((mid for mid, p in self._profiles.items() if p.is_primary), None)

            seen_ids: set = set()
            newly_connected: List[str] = []
            hdr_changed: List[str] = []
            dpi_bounds_changed: List[str] = []
            changed_ids: set = set()

            # Pre-count (luid_hi, luid_lo, target_id) across live displays to prevent ambiguous legacy migration
            luid_target_counts: Dict[Tuple[int, int, int], int] = {}
            for _info in detected_displays:
                _lt = (
                    int(_info.get("adapter_luid_high", 0) or 0),
                    int(_info.get("adapter_luid_low", 0) or 0),
                    int(_info.get("target_id", 0) or 0),
                )
                if _lt != (0, 0, 0):
                    luid_target_counts[_lt] = luid_target_counts.get(_lt, 0) + 1

            for idx, info in enumerate(detected_displays):
                gdi = str(info.get("gdi_device_name") or info.get("device_name") or f"\\\\.\\DISPLAY{idx + 1}")
                adapter = str(info.get("adapter_description") or "")
                vrect_raw = info.get("virtual_rect", (0, 0, 1920, 1080))
                vrect = (
                    int(vrect_raw[0]),
                    int(vrect_raw[1]),
                    max(1, int(vrect_raw[2])),
                    max(1, int(vrect_raw[3])),
                )
                luid_hi = int(info.get("adapter_luid_high", 0) or 0)
                luid_lo = int(info.get("adapter_luid_low", 0) or 0)
                t_id = int(info.get("target_id", 0) or 0)
                clean_dev_path = str(info.get("device_path", "") or "").strip()
                dev_path_hash = (
                    hashlib.sha256(clean_dev_path.lower().encode("utf-8")).hexdigest()[:12]
                    if clean_dev_path
                    else ""
                )
                edid_mfg = int(info.get("edid_manufacture_id", 0) or 0)
                edid_prod = int(info.get("edid_product_code_id", 0) or 0)
                mid = str(
                    info.get("monitor_id")
                    or build_stable_monitor_id(
                        gdi_device_name=gdi,
                        adapter_description=adapter,
                        adapter_luid_high=luid_hi,
                        adapter_luid_low=luid_lo,
                        target_id=t_id,
                        device_path=clean_dev_path,
                        virtual_rect=vrect,
                    )
                )
                seen_ids.add(mid)

                hdr_on = bool(info.get("hdr_enabled", True))
                dpi = float(info.get("dpi_scale", 1.0) or 1.0)
                rot = int(info.get("rotation_degrees", 0) or 0)
                is_prim = bool(info.get("is_primary", idx == 0))
                raw_sdr_nits = info.get("windows_reported_sdr_white_nits")
                if raw_sdr_nits is None and "white_scale" in info and info["white_scale"] is not None:
                    raw_sdr_nits = float(info["white_scale"]) * SCRGB_NOMINAL_UNIT_NITS
                if (
                    raw_sdr_nits is not None
                    and not isinstance(raw_sdr_nits, bool)
                    and isinstance(raw_sdr_nits, (int, float))
                    and math.isfinite(float(raw_sdr_nits))
                    and float(raw_sdr_nits) > 0.0
                ):
                    rep_sdr_nits: Optional[float] = float(
                        max(MIN_SDR_WHITE_NITS, min(MAX_SDR_WHITE_NITS, float(raw_sdr_nits)))
                    )
                else:
                    rep_sdr_nits = None
                sdr_was_queried = ("windows_reported_sdr_white_nits" in info) or ("white_scale" in info)
                raw_peak_val = info.get("windows_reported_peak_nits")
                valid_rep_peak = validate_windows_reported_peak_nits(raw_peak_val, hdr_enabled=hdr_on)
                valid_rep_ff = validate_windows_reported_full_frame_nits(
                    info.get("windows_reported_max_full_frame_nits"), hdr_enabled=hdr_on
                )
                valid_rep_min = validate_windows_reported_min_luminance_nits(
                    info.get("windows_reported_min_luminance_nits"), hdr_enabled=hdr_on
                )
                raw_cs = info.get("dxgi_color_space")
                rep_cs = int(raw_cs) if isinstance(raw_cs, int) and not isinstance(raw_cs, bool) else None
                raw_bpc = info.get("dxgi_bits_per_color")
                rep_bpc = int(raw_bpc) if isinstance(raw_bpc, int) and not isinstance(raw_bpc, bool) else None
                peak_was_queried = (
                    ("windows_reported_peak_nits" in info)
                    or bool(info.get("dxgi_hdr_metadata_queried", False))
                    or (not hdr_on)
                )

                existing = self._profiles.get(mid)
                if existing is None:
                    # Safe one-time migration from legacy LUID-only profile (`mon_luid_...`) when
                    # physical `device_path` becomes available on the exact same unambiguous target,
                    # and no other EDID-identified panel has already claimed that target.
                    migrated_from: Optional[MonitorHdrProfile] = None
                    if (
                        mid.startswith("mon_edid_")
                        and (luid_hi != 0 or luid_lo != 0 or t_id != 0)
                        and luid_target_counts.get((luid_hi, luid_lo, t_id), 0) == 1
                    ):
                        legacy_luid_id = build_stable_monitor_id(
                            adapter_luid_high=luid_hi,
                            adapter_luid_low=luid_lo,
                            target_id=t_id,
                        )
                        existing_edid_on_port = [
                            p
                            for pid, p in self._profiles.items()
                            if pid.startswith("mon_edid_")
                            and (p.adapter_luid_high, p.adapter_luid_low, p.target_id)
                            == (luid_hi, luid_lo, t_id)
                        ]
                        legacy_cand = self._profiles.get(legacy_luid_id)
                        if (
                            legacy_cand is not None
                            and not legacy_cand.device_path_hash
                            and not existing_edid_on_port
                            and (
                                not (edid_mfg and legacy_cand.edid_manufacture_id)
                                or (
                                    edid_mfg == legacy_cand.edid_manufacture_id
                                    and edid_prod == legacy_cand.edid_product_code_id
                                )
                            )
                        ):
                            migrated_from = legacy_cand
                            del self._profiles[legacy_luid_id]
                            changed_ids.add(legacy_luid_id)

                    newly_connected.append(mid)
                    changed_ids.add(mid)
                    friendly = str(info.get("friendly_name") or f"{gdi} ({adapter or 'Display'})").strip()
                    prof = MonitorHdrProfile(
                        monitor_id=mid,
                        friendly_name=friendly,
                        gdi_device_name=gdi,
                        adapter_description=adapter,
                        virtual_rect=vrect,
                        dpi_scale=dpi,
                        rotation_degrees=rot,
                        is_primary=is_prim,
                        is_connected=True,
                        hdr_enabled=hdr_on,
                        windows_reported_sdr_white_nits=rep_sdr_nits,
                        windows_reported_peak_nits=valid_rep_peak,
                        windows_reported_max_full_frame_nits=valid_rep_ff,
                        windows_reported_min_luminance_nits=valid_rep_min,
                        dxgi_color_space=rep_cs,
                        dxgi_bits_per_color=rep_bpc,
                        estimated_peak_nits=(
                            DEFAULT_ESTIMATED_HDR_PEAK_NITS if hdr_on else DEFAULT_ESTIMATED_SDR_PEAK_NITS
                        ),
                        manual_peak_nits_override=(
                            migrated_from.manual_peak_nits_override if migrated_from is not None else None
                        ),
                        manual_sdr_white_nits_override=(
                            migrated_from.manual_sdr_white_nits_override if migrated_from is not None else None
                        ),
                        default_studio_preset_id=(
                            migrated_from.default_studio_preset_id
                            if migrated_from is not None
                            else "natural_balanced"
                        ),
                        default_sdr_export_preset_id=(
                            migrated_from.default_sdr_export_preset_id
                            if migrated_from is not None
                            else "natural_balanced"
                        ),
                        default_annotation_white_nits=(
                            migrated_from.default_annotation_white_nits if migrated_from is not None else None
                        ),
                        adapter_luid_high=luid_hi,
                        adapter_luid_low=luid_lo,
                        target_id=t_id,
                        device_path_hash=dev_path_hash,
                        edid_manufacture_id=edid_mfg,
                        edid_product_code_id=edid_prod,
                        last_validated_utc=now_iso,
                    )
                else:
                    if not existing.is_connected:
                        newly_connected.append(mid)
                    if existing.hdr_enabled != hdr_on:
                        hdr_changed.append(mid)
                    if existing.virtual_rect != vrect or abs(existing.dpi_scale - dpi) > 1e-3:
                        dpi_bounds_changed.append(mid)
                    # Clear stale cached OS peak whenever HDR is off, HDR state toggled, or a live
                    # refresh explicitly reported missing/invalid peak metadata.
                    if not hdr_on:
                        next_os_peak = None
                        next_os_ff = None
                        next_os_min = None
                    elif peak_was_queried or existing.hdr_enabled != hdr_on:
                        next_os_peak = valid_rep_peak
                        next_os_ff = valid_rep_ff
                        next_os_min = valid_rep_min
                    else:
                        next_os_peak = validate_windows_reported_peak_nits(
                            existing.windows_reported_peak_nits, hdr_enabled=True
                        )
                        next_os_ff = validate_windows_reported_full_frame_nits(
                            existing.windows_reported_max_full_frame_nits, hdr_enabled=True
                        )
                        next_os_min = validate_windows_reported_min_luminance_nits(
                            existing.windows_reported_min_luminance_nits, hdr_enabled=True
                        )
                    prof = replace(
                        existing,
                        friendly_name=str(info.get("friendly_name") or existing.friendly_name),
                        gdi_device_name=gdi,
                        adapter_description=adapter or existing.adapter_description,
                        virtual_rect=vrect,
                        dpi_scale=dpi,
                        rotation_degrees=rot,
                        is_primary=is_prim,
                        is_connected=True,
                        hdr_enabled=hdr_on,
                        windows_reported_sdr_white_nits=(
                            rep_sdr_nits
                            if (rep_sdr_nits is not None or sdr_was_queried or existing.hdr_enabled != hdr_on)
                            else existing.windows_reported_sdr_white_nits
                        ),
                        windows_reported_peak_nits=next_os_peak,
                        windows_reported_max_full_frame_nits=next_os_ff,
                        windows_reported_min_luminance_nits=next_os_min,
                        dxgi_color_space=rep_cs if rep_cs is not None else existing.dxgi_color_space,
                        dxgi_bits_per_color=rep_bpc if rep_bpc is not None else existing.dxgi_bits_per_color,
                        estimated_peak_nits=(
                            DEFAULT_ESTIMATED_HDR_PEAK_NITS if hdr_on else DEFAULT_ESTIMATED_SDR_PEAK_NITS
                        ),
                        adapter_luid_high=luid_hi if (luid_hi or luid_lo or t_id) else existing.adapter_luid_high,
                        adapter_luid_low=luid_lo if (luid_hi or luid_lo or t_id) else existing.adapter_luid_low,
                        target_id=t_id if (luid_hi or luid_lo or t_id) else existing.target_id,
                        device_path_hash=dev_path_hash or existing.device_path_hash,
                        edid_manufacture_id=edid_mfg or existing.edid_manufacture_id,
                        edid_product_code_id=edid_prod or existing.edid_product_code_id,
                        last_validated_utc=now_iso,
                    )
                    if (
                        existing.is_connected != prof.is_connected
                        or existing.hdr_enabled != prof.hdr_enabled
                        or existing.effective_peak_nits != prof.effective_peak_nits
                        or existing.effective_sdr_white_nits != prof.effective_sdr_white_nits
                        or existing.windows_reported_peak_nits != prof.windows_reported_peak_nits
                        or existing.gdi_device_name != prof.gdi_device_name
                        or existing.virtual_rect != prof.virtual_rect
                        or abs(existing.dpi_scale - prof.dpi_scale) > 1e-3
                        or existing.is_primary != prof.is_primary
                    ):
                        changed_ids.add(mid)
                self._profiles[mid] = prof

            disconnected: List[str] = []
            for mid, prof in list(self._profiles.items()):
                if mid not in seen_ids and prof.is_connected:
                    disconnected.append(mid)
                    changed_ids.add(mid)
                    self._profiles[mid] = replace(
                        prof,
                        is_connected=False,
                        is_primary=False,
                        last_validated_utc=now_iso,
                    )

            new_primary = next((mid for mid, p in self._profiles.items() if p.is_connected and p.is_primary), None)
            self._revision += 1
            try:
                self._save_if_configured()
                self.last_save_error = None
                self.has_unsaved_changes = False
            except OSError as exc:
                # Never let a read-only/locked profile store block capture or live topology sync.
                self.last_save_error = str(exc)
                self.has_unsaved_changes = True
            report = DisplayTopologyChangeReport(
                connected_monitor_ids=tuple(newly_connected),
                disconnected_monitor_ids=tuple(disconnected),
                hdr_state_changed_ids=tuple(hdr_changed),
                dpi_or_bounds_changed_ids=tuple(dpi_bounds_changed),
                primary_changed=bool(prev_primary != new_primary and prev_connected),
            )
            ev = MonitorProfileChangeEvent(
                reason=str(reason),
                revision=self._revision,
                changed_monitor_ids=tuple(sorted(changed_ids)),
                topology_report=report,
            )
            cbs = list(self._subscribers)
        self._dispatch_change_event(ev, cbs)
        return report

    def resolve_profile_for_capture(
        self, frame_or_doc: Any, *, prefer_connected: bool = True
    ) -> MonitorHdrProfile:
        """
        Resolves the active `MonitorHdrProfile` for live preview / Studio binding while leaving
        `frame_or_doc.monitor_profile_snapshot` immutable as capture provenance:
          1. If the capture's recorded `monitor_id` (from `monitor_profile_snapshot` or hardware
             identity) is currently connected, returns that live profile (survives `DISPLAYn`
             renumbering).
          2. If that original panel is disconnected and `prefer_connected=True`, prefers a live
             connected display at the same GDI output, matching virtual bounds, primary display,
             or sole connected display — so editing overrides affects the connected panel and
             never mutates the disconnected panel's stored profile.
          3. Falls back to a disconnected stored match only when no connected displays exist in
             the manager, or synthesizes a profile from the capture metadata if the store is empty.
        """
        with self._lock:
            crop_meta = getattr(frame_or_doc, "crop_metadata", None)
            if crop_meta is not None:
                gdi = str(crop_meta.monitor_device_name or "\\\\.\\DISPLAY1")
                adapter = str(crop_meta.adapter_description or "")
                vrect = tuple(crop_meta.virtual_desktop_rect)
                dpi = float(crop_meta.monitor_dpi_scale or 1.0)
                rot = int(crop_meta.rotation_degrees or 0)
                is_hdr = bool(getattr(frame_or_doc, "is_genuine_hdr", True))
                ws = float(getattr(frame_or_doc, "detected_white_scale", DEFAULT_SDR_WHITE_SCALE))
            else:
                gdi = str(
                    getattr(frame_or_doc, "win32_device_name", "")
                    or getattr(frame_or_doc, "display_device", "")
                    or "\\\\.\\DISPLAY1"
                )
                adapter = str(getattr(frame_or_doc, "adapter_description", "") or "")
                vrect = tuple(getattr(frame_or_doc, "virtual_rect", (0, 0, 1920, 1080)))
                dpi = float(getattr(frame_or_doc, "monitor_dpi_scale", 1.0) or 1.0)
                rot = 0
                is_hdr = bool(getattr(frame_or_doc, "is_hdr_surface", True))
                ws = float(getattr(frame_or_doc, "detected_white_scale", DEFAULT_SDR_WHITE_SCALE))

            os_adv = getattr(frame_or_doc, "os_advanced_color_info", None)
            if not isinstance(os_adv, Mapping):
                os_adv = {}
            luid_hi = int(os_adv.get("adapter_luid_high", 0) or 0)
            luid_lo = int(os_adv.get("adapter_luid_low", 0) or 0)
            t_id = int(os_adv.get("target_id", 0) or 0)
            dev_path = str(os_adv.get("device_path", "") or "")
            vrect_4 = (int(vrect[0]), int(vrect[1]), int(vrect[2]), int(vrect[3]))

            snap = getattr(frame_or_doc, "monitor_profile_snapshot", None)
            snap_mid = ""
            if isinstance(snap, Mapping):
                snap_mid = str(snap.get("monitor_id") or "").strip()

            mid = build_stable_monitor_id(
                gdi_device_name=gdi,
                adapter_description=adapter,
                adapter_luid_high=luid_hi,
                adapter_luid_low=luid_lo,
                target_id=t_id,
                device_path=dev_path,
                virtual_rect=vrect_4,
            )

            # 1. Exact monitor_id from capture snapshot — authoritative while still connected
            if snap_mid and snap_mid in self._profiles:
                snap_prof = self._profiles[snap_mid]
                if snap_prof.is_connected or not prefer_connected:
                    return snap_prof

            # 2. Exact hardware monitor_id from capture metadata — authoritative while connected
            if mid in self._profiles:
                hw_prof = self._profiles[mid]
                if hw_prof.is_connected or not prefer_connected:
                    return hw_prof

            # 3. Live connected display matching GDI output name (e.g., same-port panel swap A -> B)
            gdi_up = gdi.strip().upper()
            connected_profiles = [p for p in self._profiles.values() if p.is_connected]
            if gdi_up:
                for p in connected_profiles:
                    if p.gdi_device_name.strip().upper() == gdi_up:
                        return p

            # 4. Other live connected display (matching virtual bounds -> primary -> sole/first connected)
            if prefer_connected and connected_profiles:
                for p in connected_profiles:
                    if tuple(p.virtual_rect) == vrect_4:
                        return p
                for p in connected_profiles:
                    if p.is_primary:
                        return p
                return connected_profiles[0]

            # 5. Disconnected fallback only when no connected profiles exist in the manager
            if snap_mid and snap_mid in self._profiles:
                return self._profiles[snap_mid]
            if mid in self._profiles:
                return self._profiles[mid]
            by_gdi = self.get_profile(gdi)
            if by_gdi is not None:
                return by_gdi

            cap_peak = validate_windows_reported_peak_nits(
                getattr(frame_or_doc, "windows_reported_peak_nits", None)
                if getattr(frame_or_doc, "windows_reported_peak_nits", None) is not None
                else os_adv.get("windows_reported_peak_nits", os_adv.get("dxgi_max_luminance_nits")),
                hdr_enabled=is_hdr,
            )
            cap_ff = validate_windows_reported_full_frame_nits(
                getattr(frame_or_doc, "windows_reported_max_full_frame_nits", None)
                if getattr(frame_or_doc, "windows_reported_max_full_frame_nits", None) is not None
                else os_adv.get("windows_reported_max_full_frame_nits", os_adv.get("dxgi_max_full_frame_luminance_nits")),
                hdr_enabled=is_hdr,
            )
            cap_min = validate_windows_reported_min_luminance_nits(
                os_adv.get("windows_reported_min_luminance_nits", os_adv.get("dxgi_min_luminance_nits")),
                hdr_enabled=is_hdr,
            )
            created = MonitorHdrProfile(
                monitor_id=mid,
                friendly_name=f"{gdi} ({adapter})" if adapter else gdi,
                gdi_device_name=gdi,
                adapter_description=adapter,
                virtual_rect=(int(vrect[0]), int(vrect[1]), int(vrect[2]), int(vrect[3])),
                dpi_scale=dpi,
                rotation_degrees=rot,
                is_primary=(int(vrect[0]) == 0 and int(vrect[1]) == 0),
                is_connected=True,
                hdr_enabled=is_hdr,
                windows_reported_sdr_white_nits=round(ws * SCRGB_NOMINAL_UNIT_NITS, 2),
                windows_reported_peak_nits=cap_peak,
                windows_reported_max_full_frame_nits=cap_ff,
                windows_reported_min_luminance_nits=cap_min,
                estimated_peak_nits=(
                    DEFAULT_ESTIMATED_HDR_PEAK_NITS if is_hdr else DEFAULT_ESTIMATED_SDR_PEAK_NITS
                ),
            )
            self._profiles[mid] = created
            self._revision += 1
            try:
                self._save_if_configured()
                self.last_save_error = None
                self.has_unsaved_changes = False
            except OSError as exc:
                self.last_save_error = str(exc)
                self.has_unsaved_changes = True
            return created

    def to_bundle_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "schema_version": MONITOR_PROFILES_SCHEMA_VERSION,
                "saved_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "profiles": [p.to_snapshot_dict() for p in self._profiles.values()],
            }

    def load_from_disk(self) -> None:
        with self._lock:
            if self._storage_path is None or not self._storage_path.is_file():
                return
            data = json.loads(self._storage_path.read_text(encoding="utf-8"))
            if not isinstance(data, Mapping) or data.get("schema_version") != MONITOR_PROFILES_SCHEMA_VERSION:
                raise HdrValidationError("Invalid monitor profile schema version on disk.")
            raw_profiles = data.get("profiles", [])
            if not isinstance(raw_profiles, list):
                raise HdrValidationError("Invalid monitor profiles list on disk.")
            loaded: Dict[str, MonitorHdrProfile] = {}
            for raw_p in raw_profiles:
                try:
                    prof = MonitorHdrProfile.from_dict(raw_p)
                    loaded[prof.monitor_id] = prof
                except Exception:
                    # Tolerate partial corruption of an individual entry without discarding valid monitors
                    continue
            self._profiles.clear()
            self._profiles.update(loaded)
            self._revision += 1
            ev = MonitorProfileChangeEvent(
                reason="load_from_disk",
                revision=self._revision,
                changed_monitor_ids=tuple(sorted(self._profiles.keys())),
            )
            cbs = list(self._subscribers)
        self._dispatch_change_event(ev, cbs)

    def _save_if_configured(self) -> None:
        if self._storage_path is not None:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_p = self._storage_path.parent / (
                f".{self._storage_path.name}.{os.getpid()}.{threading.get_ident()}.{time.perf_counter_ns()}.tmp"
            )
            try:
                tmp_p.write_text(json.dumps(self.to_bundle_dict(), indent=2, sort_keys=True), encoding="utf-8")
                os.replace(str(tmp_p), str(self._storage_path))
            finally:
                if tmp_p.exists():
                    try:
                        tmp_p.unlink()
                    except OSError:
                        pass
