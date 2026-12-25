"""
Prismwake v0.3.0 (`HDR Studio`) — Interactive Frutiger Aqua Qt HDR Studio Window (`hdrstudio.studio_window`)
=============================================================================================================
Implements the visible, interactive **Frutiger Aqua HDR Studio** window (`HdrStudioWindow` / `HdrStudioDialog`,
subclassing `QDialog` when PyQt6 is active), custom viewport/scope widgets (`HdrSplitCanvasWidget`,
`HdrScopeGraphWidget`, `ResettableAquaSlider`), and progressive background preview worker
(`StudioPreviewRenderJob`):
  - Real Visible PyQt6 Desktop Window (P0-A):
      * Inherits from `QDialog` (`QWidget`) when PyQt6 is available, creating a focusable, resizable
        Frutiger Aqua studio interface with glossy glass panels, synchronized pan/zoom preview canvas,
        draggable A/B split divider, log-nits luminance + RGB scopes graph, preset CRUD bar, and
        paired Slider + SpinBox controls with double-click per-control reset.
      * Fits cleanly on `1280x720` displays and scales across `125%`, `150%`, and `200%` DPI as well
        as secondary monitors with negative coordinates.
  - Main-Thread Signal Marshaling & Progressive Two-Phase Preview:
      * Background threads (`StudioPreviewRenderJob`) compute NumPy tone-mapping and scope arrays only
        and marshal completion back to the Qt GUI thread via a queued `pyqtSignal` (`_StudioRenderSignalRelay`).
      * Initial window open on large captures renders a fast `<= 512px` proxy immediately so the window
        never freezes on open, then refines full resolution asynchronously.
      * Monotonic `revision` numbers discard obsolete worker jobs and ignore late callbacks after close.
  - Apply vs. Cancel Isolation:
      * Clicking **Apply to Capture** (`apply_to_capture_overlay()`) commits the active slot's
        `ToneMapParameters` and rendered SDR preview to the capture document and parent overlay.
      * Clicking **Cancel** (`cancel_studio()`) or closing without applying restores the document's
        pre-Studio parameters without overwriting capture settings on `SnipOverlayWindow`.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
import weakref

import numpy as np

from .color_science import (
    DEFAULT_SDR_WHITE_NITS,
    DEFAULT_SDR_WHITE_SCALE,
    MAX_SDR_WHITE_NITS,
    MIN_SDR_WHITE_NITS,
    SCRGB_NOMINAL_UNIT_NITS,
    TONE_MAP_MODE_LABELS,
    VALID_TONE_MAP_MODES,
    downsample_scrgb_for_interactive_proxy,
    tone_map_scrgb_to_srgb,
)
from .document import (
    HdrCaptureDocument,
    ToneMapParameters,
)
from .color_science import (
    SdrSourceCannotExportHdrError,
)
from .export_pipeline import (
    DualExportResult,
    ExportLifecycleState,
    EXPORT_FORMAT_LABELS,
     ExportPathConflictReport,
    HDR_CAPABLE_EXPORT_FORMATS,
    SDR_ONLY_HDR_DISABLED_REASON,
    VALID_EXPORT_FORMATS,
    execute_hdr_studio_export,
    prepare_export_scrgb_pixels,
    inspect_export_path_conflicts,
    normalize_export_format,
)
from .hdr_compositor import (
    MAX_ANNOTATION_WHITE_NITS,
    MIN_ANNOTATION_WHITE_NITS,
    clamp_annotation_white_nits,
    composite_annotations_linear_scrgb,
)
from .jxr_wic import (
    JXR_UNAVAILABLE_ACTIONABLE_MESSAGE,
    JxrCodecUnavailableError,
    get_active_jxr_backend,
    is_jxr_codec_available,
)
from .monitor_profiles import (
    MAX_MANUAL_PEAK_NITS,
    MIN_MANUAL_PEAK_NITS,
    MonitorHdrProfile,
    MonitorProfileManager,
)
from .presets import (
    ABComparisonController,
    HdrPresetStore,
    VALID_AB_VIEW_MODES,
)
from .scopes import (
    HdrScopeAnalysis,
    SdrClippingOverlayResult,
    apply_sdr_clipping_overlay_to_preview,
    compute_hdr_scope_analysis,
    compute_sdr_clipping_overlay,
)

# Detect PyQt6 availability without forcing Qt in headless-only unit test processes
HAS_QT: bool = False
if sys.modules.get("PyQt6") is not None or "PyQt6" not in sys.modules:
    try:
        from PyQt6.QtCore import (
            QObject,
            QPointF,
            QRectF,
            Qt,
            pyqtSignal,
        )
        from PyQt6.QtGui import (
            QColor,
            QFont,
            QImage,
            QKeySequence,
            QLinearGradient,
            QPainter,
            QPainterPath,
            QPen,
            QPixmap,
            QShortcut,
        )
        from PyQt6.QtWidgets import (
            QApplication,
            QCheckBox,
            QComboBox,
            QDialog,
            QDoubleSpinBox,
            QFileDialog,
            QFrame,
            QHBoxLayout,
            QInputDialog,
            QLabel,
            QMessageBox,
            QPushButton,
            QScrollArea,
            QSizePolicy,
            QSlider,
            QSplitter,
            QVBoxLayout,
            QWidget,
        )
        HAS_QT = True
    except Exception:
        HAS_QT = False

if not HAS_QT:
    class QFileDialog:  # type: ignore[no-redef]
        @staticmethod
        def getSaveFileName(*_args: Any, **_kwargs: Any) -> Tuple[str, str]:
            return ("", "")

        @staticmethod
        def getOpenFileName(*_args: Any, **_kwargs: Any) -> Tuple[str, str]:
            return ("", "")


PARAMETER_STEP_SPECS: Dict[str, Tuple[float, float, float, float]] = {
    # field_name: (min_val, max_val, fine_step, coarse_step)
    "exposure_ev": (-6.0, 6.0, 0.05, 0.50),
    "sdr_white_nits": (MIN_SDR_WHITE_NITS, MAX_SDR_WHITE_NITS, 5.0, 25.0),
    "highlights": (-100.0, 100.0, 1.0, 10.0),
    "shadows": (-100.0, 100.0, 1.0, 10.0),
    "contrast": (0.50, 2.00, 0.02, 0.10),
    "midtone_balance": (-100.0, 100.0, 1.0, 10.0),
    "saturation": (0.00, 2.00, 0.02, 0.10),
    "highlight_desaturation": (0.00, 1.00, 0.02, 0.10),
    "knee_start": (0.50, 0.98, 0.01, 0.05),
    "max_headroom": (1.20, 25.0, 0.25, 1.00),
}

STUDIO_CONTROL_METADATA: Tuple[Tuple[str, str, str, float, float, float, int], ...] = (
    # (field_name, label, unit_suffix, min_val, max_val, single_step, decimals)
    ("exposure_ev", "Exposure", " EV", -6.0, 6.0, 0.05, 2),
    ("sdr_white_nits", "SDR Paper White", " nits", MIN_SDR_WHITE_NITS, MAX_SDR_WHITE_NITS, 5.0, 0),
    ("highlights", "Highlight Roll-Off", "", -100.0, 100.0, 1.0, 0),
    ("shadows", "Shadow Lift", "", -100.0, 100.0, 1.0, 0),
    ("contrast", "Contrast", "x", 0.50, 2.00, 0.02, 2),
    ("midtone_balance", "Midtone Balance", "", -100.0, 100.0, 1.0, 0),
    ("saturation", "Saturation", "x", 0.00, 2.00, 0.02, 2),
    ("highlight_desaturation", "Highlight Desat", "", 0.00, 1.00, 0.02, 2),
    ("knee_start", "Knee Start", "", 0.50, 0.98, 0.01, 2),
    ("max_headroom", "Max Headroom", "x", 1.20, 25.0, 0.25, 2),
)


@dataclass(frozen=True)
class StudioPreviewRenderResult:
    """Immutable output of a progressive or full-resolution HDR Studio preview render job."""
    revision: int
    is_proxy: bool
    view_mode: str
    split_ratio: float
    split_x_px: int
    composed_rgb_u8: np.ndarray        # (H, W, 3) uint8 (without clipping overlay baked into export data)
    display_rgb_u8: np.ndarray         # (H, W, 3) uint8 (with optional diagnostic clipping overlay for viewport)
    rgb_a_u8: np.ndarray
    rgb_b_u8: Optional[np.ndarray]
    scope_analysis: HdrScopeAnalysis
    clipping_result: Optional[SdrClippingOverlayResult]
    elapsed_ms: float


class StudioPreviewRenderJob:
    """
    Cancellable render job for HDR Studio preview and scopes.
    Executes pure NumPy math off the GUI thread so Qt widgets never freeze.
    """

    def __init__(
        self,
        *,
        revision: int,
        scrgb_source: np.ndarray,
        params_a: ToneMapParameters,
        params_b: Optional[ToneMapParameters],
        view_mode: str,
        split_ratio: float,
        active_slot: str,
        is_proxy: bool,
        show_clipping_overlay: bool,
        scope_roi: Optional[Tuple[int, int, int, int]] = None,
        display_peak_nits: Optional[float] = None,
        display_peak_source: str = "estimated",
    ) -> None:
        self.revision: int = int(revision)
        self.scrgb_source: np.ndarray = scrgb_source
        self.params_a: ToneMapParameters = params_a
        self.params_b: Optional[ToneMapParameters] = params_b
        self.view_mode: str = str(view_mode)
        self.split_ratio: float = float(split_ratio)
        self.active_slot: str = str(active_slot)
        self.is_proxy: bool = bool(is_proxy)
        self.show_clipping_overlay: bool = bool(show_clipping_overlay)
        self.scope_roi: Optional[Tuple[int, int, int, int]] = scope_roi
        self.display_peak_nits: Optional[float] = (
            float(display_peak_nits) if display_peak_nits is not None else None
        )
        self.display_peak_source: str = str(display_peak_source or "estimated")
        self._cancel_event = threading.Event()
        self.done_event = threading.Event()
        self.result: Optional[StudioPreviewRenderResult] = None
        self.error: Optional[BaseException] = None

    def cancel(self) -> None:
        self._cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def execute(self) -> Optional[StudioPreviewRenderResult]:
        t0 = time.perf_counter()
        try:
            if self.is_cancelled:
                return None

            work_scrgb = (
                downsample_scrgb_for_interactive_proxy(self.scrgb_source, max_edge=512)
                if self.is_proxy
                else self.scrgb_source
            )
            if self.is_cancelled:
                return None

            rgb_a, lin_a = tone_map_scrgb_to_srgb(work_scrgb, params=self.params_a, return_linear=True)
            if self.is_cancelled:
                return None

            rgb_b: Optional[np.ndarray] = None
            lin_b: Optional[np.ndarray] = None
            if self.view_mode in ("single_b", "split_ab") and self.params_b is not None:
                rgb_b, lin_b = tone_map_scrgb_to_srgb(work_scrgb, params=self.params_b, return_linear=True)
                if self.is_cancelled:
                    return None

            h, w = int(rgb_a.shape[0]), int(rgb_a.shape[1])
            if self.view_mode == "single_b" and rgb_b is not None:
                composed = rgb_b.copy()
                split_x = 0
            elif self.view_mode == "split_ab" and rgb_b is not None:
                split_x = max(0, min(w, int(round(self.split_ratio * float(w)))))
                composed = np.empty_like(rgb_a)
                if split_x > 0:
                    composed[:, :split_x, :] = rgb_a[:, :split_x, :]
                if split_x < w:
                    composed[:, split_x:, :] = rgb_b[:, split_x:, :]
                if 0 < split_x < w:
                    x0 = max(0, split_x - 1)
                    x1 = min(w, split_x + 1)
                    composed[:, x0:x1, 0] = 0
                    composed[:, x0:x1, 1] = 229
                    composed[:, x0:x1, 2] = 255
            else:
                composed = rgb_a.copy()
                split_x = w

            active_params = (
                self.params_b
                if (self.active_slot == "B" and self.params_b is not None)
                else self.params_a
            )

            eff_roi = self.scope_roi
            if self.is_proxy and eff_roi is not None:
                orig_h, orig_w = int(self.scrgb_source.shape[0]), int(self.scrgb_source.shape[1])
                sx = float(w) / float(max(1, orig_w))
                sy = float(h) / float(max(1, orig_h))
                eff_roi = (
                    int(round(eff_roi[0] * sx)),
                    int(round(eff_roi[1] * sy)),
                    max(1, int(round(eff_roi[2] * sx))),
                    max(1, int(round(eff_roi[3] * sy))),
                )

            active_lin = lin_b if (self.active_slot == "B" and lin_b is not None) else lin_a
            scope_res = compute_hdr_scope_analysis(
                work_scrgb,
                active_params,
                roi=eff_roi,
                compute_rgb_histograms=not self.is_proxy,
                display_peak_nits=self.display_peak_nits,
                display_peak_source=self.display_peak_source,
                precomputed_lin_sdr=active_lin,
            )
            if self.is_cancelled:
                return None

            clip_res: Optional[SdrClippingOverlayResult] = None
            display_rgb = composed
            if self.show_clipping_overlay:
                clip_res = compute_sdr_clipping_overlay(work_scrgb, active_params, precomputed_lin_sdr=active_lin)
                display_rgb = apply_sdr_clipping_overlay_to_preview(composed, clip_res)

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            res = StudioPreviewRenderResult(
                revision=self.revision,
                is_proxy=self.is_proxy,
                view_mode=self.view_mode,
                split_ratio=self.split_ratio,
                split_x_px=split_x,
                composed_rgb_u8=composed,
                display_rgb_u8=display_rgb,
                rgb_a_u8=rgb_a,
                rgb_b_u8=rgb_b,
                scope_analysis=scope_res,
                clipping_result=clip_res,
                elapsed_ms=elapsed_ms,
            )
            self.result = res
            return res
        except BaseException as exc:
            self.error = exc
            raise
        finally:
            self.done_event.set()


_STUDIO_EXPORT_JOB_SEQ = 0
_STUDIO_EXPORT_SEQ_LOCK = threading.Lock()
_ACTIVE_STUDIO_EXPORTS_LOCK = threading.Lock()
_ACTIVE_STUDIO_EXPORT_SNAPSHOTS: set = set()


def _next_studio_export_job_id() -> int:
    global _STUDIO_EXPORT_JOB_SEQ
    with _STUDIO_EXPORT_SEQ_LOCK:
        _STUDIO_EXPORT_JOB_SEQ += 1
        return _STUDIO_EXPORT_JOB_SEQ


def wait_for_active_studio_exports(*, timeout: float = 5.0, cancel: bool = False) -> int:
    """Waits for (or optionally cancels) any active background HDR Studio export workers."""
    with _ACTIVE_STUDIO_EXPORTS_LOCK:
        active = list(_ACTIVE_STUDIO_EXPORT_SNAPSHOTS)
    if not active:
        return 0
    if cancel:
        for snap in active:
            snap.cancel_event.set()
            if snap.worker_proceed_event is not None:
                snap.worker_proceed_event.set()
    deadline = time.perf_counter() + max(0.05, float(timeout))
    for snap in active:
        rem = max(0.01, deadline - time.perf_counter())
        snap.done_event.wait(timeout=rem)
    return len(active)


@dataclass(eq=False)
class StudioExportJobSnapshot:
    """
    Immutable, thread-safe snapshot of a direct HDR Studio export job.
    Executes linear-scRGB annotation compositing, tone-mapping, OpenEXR/JPEG XR/PNG
    encoding, atomic staging, disk verification, and durable History recording on a
    bounded background worker thread without touching any Qt widget, QPixmap, or
    GUI-thread lock.
    """
    job_id: int
    export_format: str
    save_dir: Path
    prefix: str
    active_params: ToneMapParameters
    composited_scrgb: Optional[np.ndarray]
    sdr_rgb_array: Optional[np.ndarray]
    hdr_doc: HdrCaptureDocument
    explicit_base_path: Optional[Path] = None
    conflict_policy: str = "fail"
    overwrite_approved_paths: Tuple[Path, ...] = ()
    overwrite_approved_identities: Optional[Dict[str, Tuple[str, int]]] = None
    jxr_backend: Optional[Any] = None
    allow_mock_test_backend: bool = False
    simulate_commit_replace_failure: Optional[Callable[[Path, Path, int], None]] = None
    commit_phase_hook: Optional[Callable[[int, Path, Path], None]] = None
    export_transaction_id: str = ""
    artificial_io_delay_sec: float = 0.0
    worker_started_event: Optional[threading.Event] = None
    worker_proceed_event: Optional[threading.Event] = None
    origin_document: Optional[HdrCaptureDocument] = None
    durable_callbacks: Tuple[Callable[[DualExportResult], None], ...] = ()
    post_commit_before_callbacks_hook: Optional[Callable[[Any, DualExportResult], None]] = None
    on_worker_state_cleanup: Optional[Callable[[Any], None]] = None
    studio_edit_revision: int = 0
    snapshot_created_elapsed_ms: float = 0.0
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    _durable_callbacks_lock: threading.Lock = field(default_factory=threading.Lock)
    _state_lock: threading.Lock = field(default_factory=threading.Lock)
    _succeeded_callback_indices: set = field(default_factory=set)
    origin_recorded: bool = False
    durable_callbacks_executed: bool = False
    durable_callbacks_attempts: int = 0
    durable_callback_errors: List[str] = field(default_factory=list)
    last_durable_callback_error: Optional[BaseException] = None
    files_committed: bool = False
    late_cancel_after_commit: bool = False
    lifecycle_state: str = ExportLifecycleState.INITIALIZING
    state_history: List[str] = field(default_factory=lambda: [ExportLifecycleState.INITIALIZING])
    _gui_signal_emitted: bool = False
    worker_thread_ident: Optional[int] = None
    result: Optional[DualExportResult] = None
    error: Optional[BaseException] = None
    finalized_on_gui: bool = False

    def _transition_state(self, new_state: str) -> str:
        with self._state_lock:
            self.lifecycle_state = new_state
            if not self.state_history or self.state_history[-1] != new_state:
                self.state_history.append(new_state)
            if self.result is not None:
                self.result.lifecycle_state = new_state
            return new_state

    @property
    def is_cancellable(self) -> bool:
        with self._state_lock:
            return (
                not self.files_committed
                and self.lifecycle_state in ExportLifecycleState.CANCELLABLE_STATES
            )

    @property
    def is_fully_completed(self) -> bool:
        return bool(
            self.files_committed
            and self.durable_callbacks_executed
            and self.lifecycle_state == ExportLifecycleState.COMPLETED
            and self.result is not None
            and self.result.is_fully_completed
        )

    def run_durable_callbacks_once(self) -> bool:
        """
        Executes widget-independent durable completion hooks (such as History variant
        recording) for a committed export (`res.ok and not res.cancelled`).
        - Once `res.ok` is True (files are committed on disk), a late `cancel_event.set()`
          does NOT skip History persistence.
        - Sets `durable_callbacks_executed = True` ONLY when all registered durable
          callbacks succeed without raising an exception.
        - Records any callback exception in `durable_callback_errors`, `last_durable_callback_error`,
          and `res.history_persistence_error`, leaving failed callbacks eligible for retry.
        """
        res = self.result
        if res is None or not res.ok or res.cancelled:
            return False
        with self._durable_callbacks_lock:
            if self.durable_callbacks_executed:
                return True

            self.durable_callbacks_attempts += 1
            res.history_attempts = self.durable_callbacks_attempts

            if not self.origin_recorded and self.origin_document is not None:
                try:
                    existing_paths = {v.file_path for v in self.origin_document.export_variants}
                    for v_rec in res.variants:
                        if v_rec.file_path not in existing_paths:
                            self.origin_document.record_export_variant(v_rec)
                    self.origin_recorded = True
                except Exception:
                    pass
            elif self.origin_document is None:
                self.origin_recorded = True

            self._transition_state(ExportLifecycleState.PERSISTING_HISTORY)
            if self.cancel_event.is_set():
                self.late_cancel_after_commit = True
                res.late_cancel_ignored = True

            if not self.durable_callbacks:
                self.durable_callbacks_executed = True
                self.last_durable_callback_error = None
                res.history_persisted = True
                res.history_persistence_error = ""
                res.history_retry_pending = False
                self._transition_state(ExportLifecycleState.COMPLETED)
                return True

            all_ok = True
            current_errors: List[str] = []
            for idx, cb in enumerate(self.durable_callbacks):
                if idx in self._succeeded_callback_indices:
                    continue
                try:
                    cb(res)
                    self._succeeded_callback_indices.add(idx)
                except Exception as exc:
                    all_ok = False
                    self.last_durable_callback_error = exc
                    err_msg = f"{type(exc).__name__}: {exc}"
                    current_errors.append(err_msg)
                    self.durable_callback_errors.append(err_msg)

            if self.cancel_event.is_set():
                self.late_cancel_after_commit = True
                res.late_cancel_ignored = True

            if all_ok and len(self._succeeded_callback_indices) == len(self.durable_callbacks):
                self.durable_callbacks_executed = True
                self.last_durable_callback_error = None
                res.history_persisted = True
                res.history_persistence_error = ""
                res.history_retry_pending = False
                self._transition_state(ExportLifecycleState.COMPLETED)
                return True
            else:
                self.durable_callbacks_executed = False
                res.history_persisted = False
                res.history_persistence_error = "; ".join(current_errors)
                res.history_retry_pending = True
                self._transition_state(ExportLifecycleState.HISTORY_PENDING_RETRY)
                return False

    def execute_on_worker(self) -> Optional[DualExportResult]:
        self.worker_thread_ident = threading.get_ident()
        if self.worker_started_event is not None:
            self.worker_started_event.set()
        try:
            if self.worker_proceed_event is not None:
                while not self.worker_proceed_event.wait(timeout=0.005):
                    if self.cancel_event.is_set():
                        raise InterruptedError("HDR Studio export was cancelled while waiting on barrier.")

            rem = float(self.artificial_io_delay_sec)
            while rem > 0.0:
                if self.cancel_event.is_set():
                    raise InterruptedError("HDR Studio export was cancelled.")
                step = min(0.005, rem)
                time.sleep(step)
                rem -= step

            if self.cancel_event.is_set():
                raise InterruptedError("HDR Studio export was cancelled before encoding.")

            comp_scrgb = self.composited_scrgb
            if comp_scrgb is None and self.hdr_doc.can_export_genuine_hdr:
                comp_scrgb = prepare_export_scrgb_pixels(self.hdr_doc)

            if self.cancel_event.is_set():
                raise InterruptedError("HDR Studio export was cancelled after linear compositing.")

            needs_sdr = self.export_format in ("sdr_png", "dual_png_exr", "dual_png_jxr")
            sdr_u8 = self.sdr_rgb_array
            if sdr_u8 is None and needs_sdr:
                if comp_scrgb is not None:
                    sdr_u8 = tone_map_scrgb_to_srgb(
                        comp_scrgb,
                        params=self.active_params,
                    )
                elif self.hdr_doc.sdr_preview_cache is not None:
                    sdr_u8 = np.array(self.hdr_doc.sdr_preview_cache, dtype=np.uint8, copy=True)

            if needs_sdr and sdr_u8 is None:
                raise RuntimeError("No image data available to export from HDR Studio.")

            if self.cancel_event.is_set():
                raise InterruptedError("HDR Studio export was cancelled after tone mapping.")

            self._transition_state(ExportLifecycleState.ENCODING_TEMP)
            if sdr_u8 is not None:
                self.hdr_doc.set_sdr_preview_cache(sdr_u8)

            def _wrapped_commit_hook(c_idx: int, staged_p: Path, final_p: Path) -> None:
                if c_idx == 0:
                    self._transition_state(ExportLifecycleState.COMMITTING_FILES)
                if self.commit_phase_hook is not None:
                    self.commit_phase_hook(c_idx, staged_p, final_p)

            eff_tx_id = self.export_transaction_id or f"studio_job_{self.job_id}_{self.hdr_doc.capture_id}"
            self.export_transaction_id = eff_tx_id
            res = execute_hdr_studio_export(
                export_format=self.export_format,
                save_dir=self.save_dir,
                prefix=self.prefix,
                sdr_image_obj=sdr_u8,
                hdr_doc=self.hdr_doc,
                jxr_backend=self.jxr_backend,
                allow_mock_test_backend=self.allow_mock_test_backend,
                explicit_base_path=self.explicit_base_path,
                conflict_policy=self.conflict_policy,
                overwrite_approved_paths=self.overwrite_approved_paths,
                overwrite_approved_identities=self.overwrite_approved_identities,
                cancel_check=self.cancel_event.is_set,
                simulate_commit_replace_failure=self.simulate_commit_replace_failure,
                commit_phase_hook=_wrapped_commit_hook if (self.commit_phase_hook is not None or self.simulate_commit_replace_failure is not None or self.overwrite_approved_paths) else None,
                export_transaction_id=eff_tx_id,
                precomposited_scrgb=comp_scrgb,
            )
            res.studio_edit_revision = self.studio_edit_revision
            self.result = res
            if res.files_committed and getattr(res, "commit_durability_uncertain", False):
                self.files_committed = True
                self._transition_state(ExportLifecycleState.COMMITTED_SYNC_UNCERTAIN)
                if self.cancel_event.is_set():
                    self.late_cancel_after_commit = True
                    res.late_cancel_ignored = True
            elif res.ok and not res.cancelled:
                self.files_committed = True
                res.files_committed = True
                self._transition_state(ExportLifecycleState.FILES_COMMITTED)
                if self.post_commit_before_callbacks_hook is not None:
                    try:
                        self.post_commit_before_callbacks_hook(self, res)
                    except Exception:
                        pass
                if self.cancel_event.is_set():
                    self.late_cancel_after_commit = True
                    res.late_cancel_ignored = True
                self.run_durable_callbacks_once()
            elif (not res.rollback_succeeded) or (res.rollback_recovery_record_path is not None):
                self._transition_state(ExportLifecycleState.FAILED)
            elif res.cancelled:
                self._transition_state(ExportLifecycleState.CANCELLED_PRE_COMMIT)
            else:
                self._transition_state(ExportLifecycleState.FAILED)
            return res
        except InterruptedError as exc:
            self.error = exc
            self._transition_state(ExportLifecycleState.CANCELLED_PRE_COMMIT)
            if self.result is None:
                self.result = DualExportResult(
                    ok=False,
                    export_format=self.export_format,
                    capture_id=self.hdr_doc.capture_id,
                    shared_basename=self.prefix,
                    cancelled=True,
                    rollback_succeeded=True,
                    export_transaction_id=self.export_transaction_id,
                    lifecycle_state=ExportLifecycleState.CANCELLED_PRE_COMMIT,
                    error_message=str(exc),
                )
            return self.result
        except BaseException as exc:
            self.error = exc
            self._transition_state(ExportLifecycleState.FAILED)
            return None
        finally:
            try:
                self.hdr_doc.release()
            except Exception:
                pass
            self.composited_scrgb = None
            self.sdr_rgb_array = None
            if self.on_worker_state_cleanup is not None:
                try:
                    self.on_worker_state_cleanup(self)
                except Exception:
                    pass
            self.done_event.set()


# ==============================================================================
# Custom Frutiger Aqua Qt Widgets (Defined When PyQt6 Is Available)
# ==============================================================================

if HAS_QT:

    class _StudioRenderSignalRelay(QObject):
        """Marshals background worker completions onto the main Qt GUI thread via QueuedConnection."""
        render_ready = pyqtSignal(object, object)
        export_ready = pyqtSignal(object)
        profile_changed = pyqtSignal()

    class ResettableAquaSlider(QSlider):
        """
        Horizontal Frutiger Aqua `QSlider` that resets its bound parameter to capture default
        when double-clicked (`mouseDoubleClickEvent`).
        """
        double_clicked = pyqtSignal()

        def __init__(self, parent: Optional[QWidget] = None) -> None:
            super().__init__(Qt.Orientation.Horizontal, parent)
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        def mouseDoubleClickEvent(self, event: Any) -> None:
            self.double_clicked.emit()
            event.accept()

    class HdrScopeGraphWidget(QWidget):
        """
        Visibly rendered real-time Log-Nits Luminance & RGB Histogram widget (`0.1` to `10,000` nits)
        with markers for Nominal 80 nits, Capture SDR Reference White, and Target HDR Output Peak.
        """

        def __init__(self, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self.setMinimumHeight(130)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self._scope: Optional[HdrScopeAnalysis] = None
            self.paint_count: int = 0

        def set_scope_analysis(self, scope: HdrScopeAnalysis) -> None:
            self._scope = scope
            self.update()

        def paintEvent(self, _event: Any) -> None:
            self.paint_count += 1
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(self.rect()).adjusted(2.0, 2.0, -2.0, -2.0)

            # Deep Aqua Glass Background
            bg_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            bg_grad.setColorAt(0.0, QColor(8, 28, 48, 235))
            bg_grad.setColorAt(1.0, QColor(4, 16, 30, 245))
            painter.setBrush(bg_grad)
            painter.setPen(QPen(QColor(0, 210, 255, 110), 1.2))
            painter.drawRoundedRect(rect, 8.0, 8.0)

            plot_rect = rect.adjusted(10.0, 18.0, -10.0, -20.0)
            scope = self._scope
            if scope is None or not scope.has_hdr_data or scope.num_bins <= 1:
                painter.setPen(QColor(160, 215, 240))
                painter.setFont(QFont("Segoe UI", 9))
                msg = (
                    scope.status_message
                    if scope is not None
                    else "No HDR floating-point scope data available."
                )
                painter.drawText(plot_rect, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, msg)
                painter.end()
                return

            # Draw subtle log-nits grid lines
            painter.setPen(QPen(QColor(60, 140, 180, 55), 1.0, Qt.PenStyle.DotLine))
            for frac in (0.25, 0.50, 0.75):
                gx = plot_rect.left() + frac * plot_rect.width()
                painter.drawLine(QPointF(gx, plot_rect.top()), QPointF(gx, plot_rect.bottom()))

            bins = len(scope.luma_hist_norm)
            pw_w = plot_rect.width()
            ph_h = plot_rect.height()

            def _draw_curve(norm_vals: Sequence[float], line_col: QColor, fill_col: Optional[QColor] = None) -> None:
                if not norm_vals:
                    return
                path = QPainterPath()
                path.moveTo(plot_rect.left(), plot_rect.bottom())
                for i, v in enumerate(norm_vals):
                    x = plot_rect.left() + (float(i) / float(max(1, bins - 1))) * pw_w
                    y = plot_rect.bottom() - float(max(0.0, min(1.0, v))) * ph_h
                    path.lineTo(x, y)
                path.lineTo(plot_rect.right(), plot_rect.bottom())
                path.closeSubpath()
                if fill_col is not None:
                    painter.fillPath(path, fill_col)
                painter.setPen(QPen(line_col, 1.5))
                painter.drawPath(path)

            # RGB channel curves + Luminous Cyan Luminance curve
            if any(v > 0.0 for v in scope.r_hist_norm):
                _draw_curve(scope.r_hist_norm, QColor(255, 90, 110, 150))
                _draw_curve(scope.g_hist_norm, QColor(80, 240, 150, 150))
                _draw_curve(scope.b_hist_norm, QColor(90, 175, 255, 150))
            _draw_curve(
                scope.luma_hist_norm,
                QColor(0, 238, 255, 240),
                QColor(0, 210, 255, 68),
            )

            # Markers: 80 nits, SDR Reference White, Display Peak, and Tone-Map Target
            markers = [
                (scope.nominal_80_nits_marker_norm, QColor(170, 210, 230, 160), "80n", Qt.PenStyle.DashLine, 0.0),
                (
                    scope.sdr_white_marker_norm,
                    QColor(255, 230, 90, 230),
                    f"SDR {scope.sdr_white_nits:.0f}n",
                    Qt.PenStyle.DashLine,
                    0.0,
                ),
                (
                    scope.target_peak_marker_norm,
                    QColor(255, 95, 145, 225),
                    f"Target {scope.target_peak_nits:.0f}n",
                    Qt.PenStyle.DashLine,
                    0.0,
                ),
            ]
            if scope.display_peak_marker_norm is not None and scope.display_peak_nits is not None:
                near_target = abs(scope.display_peak_marker_norm - scope.target_peak_marker_norm) < 0.14
                markers.append(
                    (
                        scope.display_peak_marker_norm,
                        QColor(120, 255, 195, 230),
                        f"Disp {scope.display_peak_nits:.0f}n",
                        Qt.PenStyle.DotLine,
                        11.0 if near_target else 0.0,
                    )
                )
            painter.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            for m_norm, m_col, m_label, pen_style, y_off in markers:
                mx = plot_rect.left() + float(max(0.0, min(1.0, m_norm))) * pw_w
                painter.setPen(QPen(m_col, 1.3, pen_style))
                painter.drawLine(QPointF(mx, plot_rect.top()), QPointF(mx, plot_rect.bottom()))
                painter.setPen(m_col)
                lbl_x = max(plot_rect.left(), min(plot_rect.right() - 56.0, mx - 20.0))
                lbl_y = plot_rect.top() - 4.0 + y_off
                painter.drawText(QPointF(lbl_x, lbl_y), m_label)

            # Axis labels
            painter.setPen(QColor(150, 210, 235))
            painter.setFont(QFont("Segoe UI", 7))
            painter.drawText(QPointF(plot_rect.left(), rect.bottom() - 4.0), "0.1 nits")
            painter.drawText(QPointF(plot_rect.center().x() - 20.0, rect.bottom() - 4.0), "100 nits")
            painter.drawText(QPointF(plot_rect.right() - 48.0, rect.bottom() - 4.0), "10,000 nits")
            painter.end()

    class HdrSplitCanvasWidget(QWidget):
        """
        Interactive HDR Studio preview viewport supporting:
          - Synchronized Zoom & Pan
          - Mouse-draggable A/B Split Divider in `split_ab` view mode
          - Glossy Frutiger Aqua A/B slot badges & Reference Hold indicator
        """
        split_ratio_dragged = pyqtSignal(float, bool)
        pan_changed = pyqtSignal(float, float)
        zoom_wheel_stepped = pyqtSignal(int)

        def __init__(self, studio_window: "HdrStudioWindow", parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._studio = studio_window
            self.setMinimumSize(360, 240)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self.setMouseTracking(True)
            self._pixmap: Optional[QPixmap] = None
            self._dragging_divider: bool = False
            self._panning: bool = False
            self._last_mouse_pos = QPointF(0.0, 0.0)
            self.paint_count: int = 0

        def set_rgb_frame(self, rgb_u8: np.ndarray) -> None:
            arr = np.ascontiguousarray(rgb_u8[:, :, :3], dtype=np.uint8)
            h, w, _ = arr.shape
            qimg = QImage(arr.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
            self._pixmap = QPixmap.fromImage(qimg)
            self.update()

        def _compute_image_target_rect(self) -> QRectF:
            if self._pixmap is None or self._pixmap.isNull():
                return QRectF(self.rect()).adjusted(12.0, 12.0, -12.0, -12.0)
            avail = QRectF(self.rect()).adjusted(14.0, 14.0, -14.0, -14.0)
            pw = float(max(1, self._pixmap.width()))
            ph = float(max(1, self._pixmap.height()))
            if self._studio.zoom_mode == "fit":
                scale = min(avail.width() / pw, avail.height() / ph)
            else:
                scale = float(self._studio.zoom_factor)
            tw = pw * scale
            th = ph * scale
            pan_x, pan_y = self._studio.pan_offset_xy
            cx = avail.center().x() - tw * 0.5 + pan_x
            cy = avail.center().y() - th * 0.5 + pan_y
            return QRectF(cx, cy, tw, th)

        def mousePressEvent(self, event: Any) -> None:
            pos = event.position()
            self._last_mouse_pos = pos
            if event.button() == Qt.MouseButton.LeftButton:
                img_rc = self._compute_image_target_rect()
                if self._studio.ab_controller.view_mode == "split_ab" and img_rc.width() > 8.0:
                    div_x = img_rc.left() + self._studio.ab_controller.split_ratio * img_rc.width()
                    if abs(pos.x() - div_x) <= 14.0:
                        self._dragging_divider = True
                        event.accept()
                        return
                self._panning = True
                event.accept()

        def mouseMoveEvent(self, event: Any) -> None:
            pos = event.position()
            img_rc = self._compute_image_target_rect()
            if self._dragging_divider and img_rc.width() > 4.0:
                ratio = (pos.x() - img_rc.left()) / img_rc.width()
                self.split_ratio_dragged.emit(float(max(0.0, min(1.0, ratio))), True)
                event.accept()
                return
            if self._panning:
                dx = pos.x() - self._last_mouse_pos.x()
                dy = pos.y() - self._last_mouse_pos.y()
                self._last_mouse_pos = pos
                px, py = self._studio.pan_offset_xy
                self.pan_changed.emit(px + dx, py + dy)
                self.update()
                event.accept()

        def mouseReleaseEvent(self, event: Any) -> None:
            if self._dragging_divider:
                self._dragging_divider = False
                img_rc = self._compute_image_target_rect()
                if img_rc.width() > 4.0:
                    ratio = (event.position().x() - img_rc.left()) / img_rc.width()
                    self.split_ratio_dragged.emit(float(max(0.0, min(1.0, ratio))), False)
            self._panning = False
            event.accept()

        def wheelEvent(self, event: Any) -> None:
            delta = event.angleDelta().y()
            if delta != 0:
                self.zoom_wheel_stepped.emit(1 if delta > 0 else -1)
                event.accept()

        def paintEvent(self, _event: Any) -> None:
            self.paint_count += 1
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

            outer = QRectF(self.rect()).adjusted(2.0, 2.0, -2.0, -2.0)
            bg = QLinearGradient(outer.topLeft(), outer.bottomLeft())
            bg.setColorAt(0.0, QColor(6, 22, 38, 245))
            bg.setColorAt(1.0, QColor(3, 12, 22, 250))
            painter.setBrush(bg)
            painter.setPen(QPen(QColor(0, 200, 255, 115), 1.3))
            painter.drawRoundedRect(outer, 10.0, 10.0)

            if self._pixmap is not None and not self._pixmap.isNull():
                target_rc = self._compute_image_target_rect()
                painter.save()
                clip_path = QPainterPath()
                clip_path.addRoundedRect(outer.adjusted(4.0, 4.0, -4.0, -4.0), 8.0, 8.0)
                painter.setClipPath(clip_path)
                painter.drawPixmap(target_rc.toRect(), self._pixmap)

                # Draw interactive split divider handle in split_ab mode
                vm = self._studio.ab_controller.view_mode
                if vm == "split_ab" and not self._studio.reference_hold_active:
                    div_x = target_rc.left() + self._studio.ab_controller.split_ratio * target_rc.width()
                    painter.setPen(QPen(QColor(0, 238, 255, 235), 2.0))
                    painter.drawLine(QPointF(div_x, target_rc.top()), QPointF(div_x, target_rc.bottom()))
                    handle_rc = QRectF(div_x - 13.0, target_rc.center().y() - 18.0, 26.0, 36.0)
                    painter.setBrush(QColor(8, 42, 72, 230))
                    painter.setPen(QPen(QColor(0, 242, 255), 1.6))
                    painter.drawRoundedRect(handle_rc, 8.0, 8.0)
                    painter.setPen(QColor(225, 250, 255))
                    painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                    painter.drawText(handle_rc, Qt.AlignmentFlag.AlignCenter, "A|B")

                # Draw A / B / Reference pill badges
                painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                if self._studio.reference_hold_active:
                    ref_rc = QRectF(outer.left() + 14.0, outer.top() + 14.0, 270.0, 26.0)
                    painter.setBrush(QColor(180, 95, 12, 225))
                    painter.setPen(QPen(QColor(255, 210, 90), 1.2))
                    painter.drawRoundedRect(ref_rc, 7.0, 7.0)
                    painter.setPen(QColor(255, 250, 230))
                    painter.drawText(ref_rc, Qt.AlignmentFlag.AlignCenter, "REFERENCE HOLD (Capture Default)")
                else:
                    if vm in ("single_a", "split_ab"):
                        a_rc = QRectF(outer.left() + 14.0, outer.top() + 14.0, 190.0, 24.0)
                        painter.setBrush(QColor(8, 48, 82, 215))
                        painter.setPen(QPen(QColor(0, 225, 255, 190), 1.1))
                        painter.drawRoundedRect(a_rc, 6.0, 6.0)
                        painter.setPen(QColor(215, 248, 255))
                        painter.drawText(
                            a_rc.adjusted(8.0, 0.0, -8.0, 0.0),
                            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                            f"A: {self._studio.ab_controller.preset_a_name}",
                        )
                    if vm in ("single_b", "split_ab"):
                        b_rc = QRectF(outer.right() - 204.0, outer.top() + 14.0, 190.0, 24.0)
                        painter.setBrush(QColor(16, 62, 78, 215))
                        painter.setPen(QPen(QColor(90, 255, 210, 190), 1.1))
                        painter.drawRoundedRect(b_rc, 6.0, 6.0)
                        painter.setPen(QColor(220, 255, 245))
                        painter.drawText(
                            b_rc.adjusted(8.0, 0.0, -8.0, 0.0),
                            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                            f"B: {self._studio.ab_controller.preset_b_name}",
                        )
                painter.restore()
            painter.end()


_STUDIO_BASE_CLASS = QDialog if HAS_QT else object


class _StudioCallbackSignal:
    """Lightweight signal supporting .connect() and .emit() in both Qt and headless modes."""
    def __init__(self) -> None:
        self._callbacks: List[Callable[..., Any]] = []

    def connect(self, cb: Callable[..., Any]) -> None:
        if cb not in self._callbacks:
            self._callbacks.append(cb)

    def emit(self, *args: Any) -> None:
        for cb in list(self._callbacks):
            try:
                cb(*args)
            except RuntimeError:
                pass


@dataclass(frozen=True)
class _StudioEditSnapshot:
    """Full A/B edit boundary snapshot used for undo/redo, drag coalescing, and Cancel rollback."""
    params_a: ToneMapParameters
    preset_a_name: str
    params_b: ToneMapParameters
    preset_b_name: str
    active_slot: str
    link_exposure: bool
    is_link_sync_edit: bool = False


@dataclass(frozen=True)
class _StudioUndoOperation:
    """
    Immutable before/after edit operation stored on the undo/redo stacks.
    Preserves what the original edit actually changed (including explicit EV change
    flags and the authoritative target slot) independently of later linked-mode
    projection, view switches, or repeated undo/redo replay.
    """
    before: _StudioEditSnapshot
    after: _StudioEditSnapshot
    target_slot: Optional[str] = None
    is_link_sync_edit: bool = False

    @property
    def a_ev_changed(self) -> bool:
        return abs(self.after.params_a.exposure_ev - self.before.params_a.exposure_ev) > 1e-9

    @property
    def b_ev_changed(self) -> bool:
        return abs(self.after.params_b.exposure_ev - self.before.params_b.exposure_ev) > 1e-9


class HdrStudioWindow(_STUDIO_BASE_CLASS):  # type: ignore[misc]
    """
    Prismwake v0.3.0 Interactive Frutiger Aqua **HDR Studio** Window (`QDialog` subclass when
    PyQt6 is available) and Non-Destructive HDR Grading Controller.
    """

    def __init__(
        self,
        document: HdrCaptureDocument,
        *,
        preset_store: Optional[HdrPresetStore] = None,
        monitor_manager: Optional[MonitorProfileManager] = None,
        save_dir: Optional[Path | str] = None,
        screenshot_prefix: str = "Prismwake",
        on_apply_to_overlay: Optional[Callable[[ToneMapParameters, np.ndarray], None]] = None,
        parent: Optional[Any] = None,
    ) -> None:
        self._has_qt_gui: bool = False
        if HAS_QT:
            if QApplication.instance() is None:
                # Ensure a QApplication exists if a test constructs HdrStudioWindow directly
                self._owned_qapp = QApplication([])
            parent_qwidget = parent if isinstance(parent, QWidget) else None
            super().__init__(parent_qwidget)
            self._has_qt_gui = True

        self._lock = threading.RLock()
        self.document: HdrCaptureDocument = document
        self.preset_store: HdrPresetStore = preset_store or HdrPresetStore()
        self.monitor_manager: MonitorProfileManager = monitor_manager or MonitorProfileManager()
        self.monitor_profile: MonitorHdrProfile = self.monitor_manager.resolve_profile_for_capture(
            document
        )
        self._monitor_manager_revision: int = int(getattr(self.monitor_manager, "revision", 0))
        self._monitor_profile_unsub: Optional[Callable[[], None]] = None
        self._updating_monitor_override: bool = False
        if not self.document.monitor_profile_snapshot:
            self.document.monitor_profile_snapshot = self.monitor_profile.to_snapshot_dict()

        self.save_dir: Path = Path(save_dir or Path.cwd()).expanduser()
        self.screenshot_prefix: str = str(screenshot_prefix or "Prismwake")
        self._on_apply_to_overlay = on_apply_to_overlay
        self._parent_ref = parent
        self.applied_to_capture = _StudioCallbackSignal()
        self.export_completed = _StudioCallbackSignal()
        self._durable_export_callbacks: List[Callable[[DualExportResult], None]] = []
        self.history_warnings: List[str] = []
        self.last_export_status_text: str = ""

        # Snapshot pre-Studio committed state so Cancel never overwrites capture settings
        self._committed_params: ToneMapParameters = document.tone_map_params.clamped()
        self._committed_annotation_white_nits: float = float(document.annotation_reference_white_nits)
        self._active_params_at_close: Optional[ToneMapParameters] = None
        self._annotations_at_close: Optional[List[Dict[str, Any]]] = None
        self._ann_white_nits_at_close: Optional[float] = None
        self._edit_revision: int = 0
        self._applied_to_overlay: bool = False
        self._cancelled_by_user: bool = False
        self._close_event_depth: int = 0

        # Resolve initial Slot A matched headroom against the live connected display profile
        initial_params_a = self._resolve_params_for_current_profile(self._committed_params)
        if initial_params_a != self._committed_params:
            self.document.update_tone_map_parameters(initial_params_a, regenerate_preview=False)

        # Initialize A/B controller with document's active parameters in Slot A and Highlight Recovery in Slot B
        self.ab_controller = ABComparisonController(
            initial_params_a=initial_params_a,
            preset_a_name="Capture Default",
            preset_b_name="Highlight Recovery",
            view_mode="single_a",
            split_ratio=0.50,
            link_exposure=False,
        )

        # Viewport & panel state
        self._zoom_mode: str = "fit"
        self._zoom_factor: float = 1.0
        self._pan_offset_xy: Tuple[float, float] = (0.0, 0.0)
        self._reference_hold_active: bool = False
        self._show_clipping_overlay: bool = False
        self._scope_roi: Optional[Tuple[int, int, int, int]] = None
        self._adjustments_panel_visible: bool = True
        self._scopes_panel_visible: bool = True

        # Committed A/B session boundary (restored on Cancel / Reject / unapplied Close)
        self._committed_ab_snapshot: _StudioEditSnapshot = _StudioEditSnapshot(
            params_a=self.ab_controller.params_a.clamped(),
            preset_a_name=str(self.ab_controller.preset_a_name),
            params_b=self.ab_controller.params_b.clamped(),
            preset_b_name=str(self.ab_controller.preset_b_name),
            active_slot=str(self.ab_controller.active_slot),
            link_exposure=bool(self.ab_controller.link_exposure),
        )
        self._committed_view_mode: str = str(self.ab_controller.view_mode)

        # Undo / Redo stacks of full A/B snapshots + in-progress drag boundary
        self._undo_stack: List[_StudioUndoOperation] = []
        self._redo_stack: List[_StudioUndoOperation] = []
        self._drag_undo_snapshot: Optional[_StudioEditSnapshot] = None
        self._drag_target_slot: Optional[str] = None

        # Progressive preview revision & worker management
        self._latest_revision: int = 0
        self._applied_revision: int = 0
        self._active_job: Optional[StudioPreviewRenderJob] = None
        self._last_render_result: Optional[StudioPreviewRenderResult] = None
        self._composited_linear_scrgb: Optional[np.ndarray] = None
        self._disposed: bool = False
        self._late_callbacks_ignored: int = 0
        self._cancelled_jobs_count: int = 0
        self._main_thread_gui_updates: int = 0
        self._last_gui_update_thread_ident: Optional[int] = None
        self._gui_thread_ident: int = threading.get_ident()
        self._last_export_result: Optional[DualExportResult] = None
        self._last_rollback_recovery_record_path: Optional[Path] = None
        self._pending_export_recovery_records: List[Path] = []
        self._pending_export_cleanup_records: List[Path] = []
        self._pending_ambiguous_legacy_records: List[Path] = []
        self._last_export_snapshot: Optional[StudioExportJobSnapshot] = None
        self._active_export_snapshot: Optional[StudioExportJobSnapshot] = None
        self._export_in_progress: bool = False
        self._rejected_concurrent_exports: int = 0
        self.last_export_worker_thread_ident: Optional[int] = None
        self._last_export_dir: Path = self.save_dir
        self._export_conflict_callback: Optional[
            Callable[[ExportPathConflictReport], Tuple[str, Sequence[Path | str]]]
        ] = None
        self._syncing_widgets: bool = False

        # Widget registries for programmatic & interactive inspection
        self.slider_controls: Dict[str, Any] = {}
        self.spinbox_controls: Dict[str, Any] = {}

        if self._has_qt_gui:
            self._signal_relay = _StudioRenderSignalRelay(self)
            self._signal_relay.render_ready.connect(
                self._on_worker_render_ready_main_thread,
                Qt.ConnectionType.QueuedConnection,
            )
            self._signal_relay.export_ready.connect(
                self._on_worker_export_ready_main_thread,
                Qt.ConnectionType.QueuedConnection,
            )
            self._signal_relay.profile_changed.connect(
                self._on_monitor_profile_changed_main_thread,
                Qt.ConnectionType.QueuedConnection,
            )
            self._build_frutiger_aqua_ui()

        self._subscribe_to_monitor_manager()

        # Precompute linear-composited scRGB source for previewing
        self._rebuild_composited_linear_source()

        # Initial render: use fast proxy first if capture is large (> 512px) so window open never freezes,
        # then schedule asynchronous full-resolution refinement.
        cw = int(self.document.crop_metadata.crop_width)
        ch = int(self.document.crop_metadata.crop_height)
        if max(cw, ch) > 512 and self.document.can_export_genuine_hdr:
            self.render_preview_sync(is_proxy=True)
            if self._has_qt_gui:
                self.schedule_preview_render_async(is_proxy=False)
        else:
            self.render_preview_sync(is_proxy=False)

        # P1-4: Discover any pending export rollback/cleanup recovery records on Studio launch
        self.discover_pending_export_recoveries()

    # ------------------------------------------------------------------
    # Frutiger Aqua Qt GUI Construction & Widget Synchronization
    # ------------------------------------------------------------------

    def _build_frutiger_aqua_ui(self) -> None:
        cw = int(self.document.crop_metadata.crop_width)
        ch = int(self.document.crop_metadata.crop_height)
        mon_name = self.monitor_profile.friendly_name or self.monitor_profile.gdi_device_name
        self.setWindowTitle(f"Prismwake HDR Studio — {cw}×{ch} Linear scRGB ({mon_name})")
        self.setMinimumSize(960, 600)
        self.resize(1180, 740)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setStyleSheet(
            """
            QDialog {
                background-color: #061829;
                color: #E6F9FF;
                font-family: "Segoe UI", "Inter", sans-serif;
            }
            QFrame#AquaHeaderFrame, QFrame#AquaPresetFrame, QFrame#AquaFooterFrame, QFrame#AquaSidePanel {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(14, 52, 86, 230),
                    stop:0.5 rgba(8, 34, 58, 235),
                    stop:1 rgba(5, 22, 40, 245));
                border: 1px solid rgba(0, 215, 255, 120);
                border-radius: 9px;
            }
            QLabel {
                color: #DDF7FF;
            }
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(36, 118, 172, 230),
                    stop:0.5 rgba(18, 82, 130, 235),
                    stop:1 rgba(10, 56, 96, 245));
                color: #F0FCFF;
                border: 1px solid rgba(80, 228, 255, 150);
                border-radius: 6px;
                padding: 4px 10px;
                font-weight: 600;
            }
            QPushButton:hover {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(56, 158, 220, 245),
                    stop:1 rgba(20, 96, 154, 245));
                border: 1px solid rgba(150, 245, 255, 230);
            }
            QPushButton:checked {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(0, 212, 255, 235),
                    stop:1 rgba(0, 128, 185, 245));
                color: #031524;
                border: 1px solid #B8FFFF;
            }
            QPushButton#ApplyBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(32, 198, 136, 240),
                    stop:1 rgba(14, 128, 84, 245));
                border: 1px solid #78FFD0;
            }
            QPushButton#ExportBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(0, 184, 245, 240),
                    stop:1 rgba(0, 110, 175, 245));
                border: 1px solid #88F0FF;
            }
            QComboBox, QDoubleSpinBox {
                background-color: rgba(6, 26, 46, 235);
                color: #ECFAFF;
                border: 1px solid rgba(0, 198, 245, 130);
                border-radius: 5px;
                padding: 2px 6px;
            }
            QSlider::groove:horizontal {
                height: 6px;
                background: rgba(6, 28, 48, 230);
                border: 1px solid rgba(0, 190, 240, 100);
                border-radius: 3px;
            }
            QSlider::sub-page:horizontal {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #0088CC, stop:1 #00E5FF);
                border-radius: 3px;
            }
            QSlider::handle:horizontal {
                background: q radialgradient(cx:0.4, cy:0.4, radius:0.7,
                    fx:0.3, fy:0.3, stop:0 #FFFFFF, stop:0.5 #68F0FF, stop:1 #0098D8);
                border: 1px solid #D0FFFF;
                width: 14px;
                margin-top: -5px;
                margin-bottom: -5px;
                border-radius: 7px;
            }
            """
        )

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(6)

        # 1. Top Header Bar (Monitor Provenance, A/B View Modes, Zoom & Panel Toggles)
        self.header_frame = QFrame(self)
        self.header_frame.setObjectName("AquaHeaderFrame")
        header_layout = QHBoxLayout(self.header_frame)
        header_layout.setContentsMargins(10, 6, 10, 6)
        header_layout.setSpacing(6)

        self.monitor_badge_label = QLabel(
            f"Display: {self.monitor_profile.gdi_device_name} • "
            f"SDR White: {self.monitor_profile.sdr_white_luminance_badge} • "
            f"Display Peak: {self.monitor_profile.peak_luminance_badge}",
            self.header_frame,
        )
        self.monitor_badge_label.setStyleSheet("font-size: 11px; color: #9BEBFF; font-weight: 600;")
        header_layout.addWidget(self.monitor_badge_label)
        header_layout.addStretch(1)

        self.view_single_a_btn = QPushButton("Single A", self.header_frame)
        self.view_single_a_btn.setCheckable(True)
        self.view_single_a_btn.clicked.connect(lambda: self.set_view_mode("single_a"))
        header_layout.addWidget(self.view_single_a_btn)

        self.view_single_b_btn = QPushButton("Single B", self.header_frame)
        self.view_single_b_btn.setCheckable(True)
        self.view_single_b_btn.clicked.connect(lambda: self.set_view_mode("single_b"))
        header_layout.addWidget(self.view_single_b_btn)

        self.view_split_ab_btn = QPushButton("Split A | B", self.header_frame)
        self.view_split_ab_btn.setCheckable(True)
        self.view_split_ab_btn.clicked.connect(lambda: self.set_view_mode("split_ab"))
        header_layout.addWidget(self.view_split_ab_btn)

        self.active_slot_combo = QComboBox(self.header_frame)
        self.active_slot_combo.addItem("Edit Slot A", "A")
        self.active_slot_combo.addItem("Edit Slot B", "B")
        self.active_slot_combo.currentIndexChanged.connect(self._on_active_slot_combo_changed)
        header_layout.addWidget(self.active_slot_combo)

        self.copy_a_to_b_btn = QPushButton("A → B", self.header_frame)
        self.copy_a_to_b_btn.setToolTip("Copy Slot A parameters into Slot B")
        self.copy_a_to_b_btn.clicked.connect(self.copy_a_to_b)
        header_layout.addWidget(self.copy_a_to_b_btn)

        self.copy_b_to_a_btn = QPushButton("B → A", self.header_frame)
        self.copy_b_to_a_btn.setToolTip("Copy Slot B parameters into Slot A")
        self.copy_b_to_a_btn.clicked.connect(self.copy_b_to_a)
        header_layout.addWidget(self.copy_b_to_a_btn)

        self.swap_ab_btn = QPushButton("Swap A↔B", self.header_frame)
        self.swap_ab_btn.setToolTip("Swap Slot A and Slot B parameters")
        self.swap_ab_btn.clicked.connect(self.swap_a_and_b)
        header_layout.addWidget(self.swap_ab_btn)

        self.link_exposure_chk = QCheckBox("Link EV", self.header_frame)
        self.link_exposure_chk.toggled.connect(self._on_link_exposure_toggled)
        header_layout.addWidget(self.link_exposure_chk)

        self.zoom_fit_btn = QPushButton("Fit", self.header_frame)
        self.zoom_fit_btn.clicked.connect(self._on_zoom_fit_clicked)
        header_layout.addWidget(self.zoom_fit_btn)

        self.zoom_100_btn = QPushButton("1:1", self.header_frame)
        self.zoom_100_btn.clicked.connect(self._on_zoom_100_clicked)
        header_layout.addWidget(self.zoom_100_btn)

        self.zoom_out_btn = QPushButton("−", self.header_frame)
        self.zoom_out_btn.clicked.connect(self._on_zoom_out_clicked)
        header_layout.addWidget(self.zoom_out_btn)

        self.zoom_in_btn = QPushButton("+", self.header_frame)
        self.zoom_in_btn.clicked.connect(self._on_zoom_in_clicked)
        header_layout.addWidget(self.zoom_in_btn)

        self.toggle_scopes_btn = QPushButton("Scopes", self.header_frame)
        self.toggle_scopes_btn.setCheckable(True)
        self.toggle_scopes_btn.setChecked(True)
        self.toggle_scopes_btn.toggled.connect(self.set_scopes_panel_visible)
        header_layout.addWidget(self.toggle_scopes_btn)

        self.toggle_adjustments_btn = QPushButton("Adjustments", self.header_frame)
        self.toggle_adjustments_btn.setCheckable(True)
        self.toggle_adjustments_btn.setChecked(True)
        self.toggle_adjustments_btn.toggled.connect(self.set_adjustments_panel_visible)
        header_layout.addWidget(self.toggle_adjustments_btn)

        root_layout.addWidget(self.header_frame)

        # 2. Preset Management Bar
        self.preset_frame = QFrame(self)
        self.preset_frame.setObjectName("AquaPresetFrame")
        preset_layout = QHBoxLayout(self.preset_frame)
        preset_layout.setContentsMargins(10, 5, 10, 5)
        preset_layout.setSpacing(6)

        preset_layout.addWidget(QLabel("Preset:", self.preset_frame))
        self.preset_combo = QComboBox(self.preset_frame)
        self.preset_combo.setMinimumWidth(190)
        self._refresh_preset_combo()
        self.preset_combo.activated.connect(self._on_preset_combo_activated)
        preset_layout.addWidget(self.preset_combo)

        self.save_preset_btn = QPushButton("Save Preset...", self.preset_frame)
        self.save_preset_btn.clicked.connect(self._on_save_preset_clicked)
        preset_layout.addWidget(self.save_preset_btn)

        self.rename_preset_btn = QPushButton("Rename...", self.preset_frame)
        self.rename_preset_btn.clicked.connect(self._on_rename_preset_clicked)
        preset_layout.addWidget(self.rename_preset_btn)

        self.delete_preset_btn = QPushButton("Delete", self.preset_frame)
        self.delete_preset_btn.clicked.connect(self._on_delete_preset_clicked)
        preset_layout.addWidget(self.delete_preset_btn)

        self.import_presets_btn = QPushButton("Import JSON...", self.preset_frame)
        self.import_presets_btn.clicked.connect(self._on_import_presets_clicked)
        preset_layout.addWidget(self.import_presets_btn)

        self.export_presets_btn = QPushButton("Export JSON...", self.preset_frame)
        self.export_presets_btn.clicked.connect(self._on_export_presets_clicked)
        preset_layout.addWidget(self.export_presets_btn)

        preset_layout.addStretch(1)
        self.ab_diff_label = QLabel("", self.preset_frame)
        self.ab_diff_label.setStyleSheet("font-size: 11px; color: #AEEFFF;")
        preset_layout.addWidget(self.ab_diff_label)
        self.ab_diff_label.setVisible(False)

        root_layout.addWidget(self.preset_frame)

        # 3. Main Splitter: Left/Center Interactive Canvas | Right Scopes & Adjustments Panel
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.canvas_widget = HdrSplitCanvasWidget(self, self.main_splitter)
        self.canvas_widget.split_ratio_dragged.connect(self._on_canvas_split_dragged)
        self.canvas_widget.pan_changed.connect(self.set_pan_offset)
        self.canvas_widget.zoom_wheel_stepped.connect(
            lambda step: self.zoom_in() if step > 0 else self.zoom_out()
        )
        self.main_splitter.addWidget(self.canvas_widget)

        self.right_panel = QFrame(self.main_splitter)
        self.right_panel.setObjectName("AquaSidePanel")
        self.right_panel.setMinimumWidth(350)
        self.right_panel.setMaximumWidth(450)
        right_layout = QVBoxLayout(self.right_panel)
        right_layout.setContentsMargins(10, 8, 10, 8)
        right_layout.setSpacing(8)

        # 3A. Scopes Container
        self.scopes_container = QWidget(self.right_panel)
        scopes_layout = QVBoxLayout(self.scopes_container)
        scopes_layout.setContentsMargins(0, 0, 0, 0)
        scopes_layout.setSpacing(4)

        scopes_hdr = QHBoxLayout()
        scopes_hdr_lbl = QLabel("Linear scRGB Luminance & Nits Scope", self.scopes_container)
        scopes_hdr_lbl.setStyleSheet("font-weight: 700; color: #7CEEFF;")
        scopes_hdr.addWidget(scopes_hdr_lbl)
        scopes_hdr.addStretch(1)
        self.clipping_overlay_chk = QCheckBox("Clipping Overlay", self.scopes_container)
        self.clipping_overlay_chk.setToolTip(
            "Highlight pixels saturated at the post-tone-mapped SDR output (never baked into exported files)"
        )
        self.clipping_overlay_chk.toggled.connect(self.set_show_clipping_overlay)
        scopes_hdr.addWidget(self.clipping_overlay_chk)
        scopes_layout.addLayout(scopes_hdr)

        self.scope_graph_widget = HdrScopeGraphWidget(self.scopes_container)
        scopes_layout.addWidget(self.scope_graph_widget)

        self.diagnostics_toggle_btn = QPushButton("▸ Diagnostics & A/B Diff", self.scopes_container)
        self.diagnostics_toggle_btn.setCheckable(True)
        self.diagnostics_toggle_btn.setChecked(False)
        if hasattr(self.diagnostics_toggle_btn, "setAccessibleName"):
            self.diagnostics_toggle_btn.setAccessibleName("Toggle diagnostic readouts and A/B difference summary")
        self.diagnostics_toggle_btn.toggled.connect(self.set_diagnostics_expanded)
        scopes_layout.addWidget(self.diagnostics_toggle_btn)

        self.scope_stats_label = QLabel("", self.scopes_container)
        self.scope_stats_label.setStyleSheet("font-size: 11px; color: #C8F4FF;")
        self.scope_stats_label.setWordWrap(True)
        self.scope_stats_label.setVisible(False)
        scopes_layout.addWidget(self.scope_stats_label)

        right_layout.addWidget(self.scopes_container)

        # 3B. Adjustments Container (Scrollable)
        self.adjustments_scroll = QScrollArea(self.right_panel)
        self.adjustments_scroll.setWidgetResizable(True)
        self.adjustments_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.adjustments_scroll_content = QWidget(self.adjustments_scroll)
        adj_layout = QVBoxLayout(self.adjustments_scroll_content)
        adj_layout.setContentsMargins(2, 2, 4, 2)
        adj_layout.setSpacing(6)

        # Collapsible Advanced Tuning & Display Peak section (collapsed by default so primary sliders & preview dominate)
        self.advanced_tuning_toggle_btn = QPushButton("▸ Advanced Tuning & Display Peak", self.adjustments_scroll_content)
        self.advanced_tuning_toggle_btn.setCheckable(True)
        self.advanced_tuning_toggle_btn.setChecked(False)
        if hasattr(self.advanced_tuning_toggle_btn, "setAccessibleName"):
            self.advanced_tuning_toggle_btn.setAccessibleName("Toggle advanced tone-mapping and display peak controls")
        self.advanced_tuning_toggle_btn.toggled.connect(self.set_advanced_tuning_expanded)
        self.advanced_tuning_section = QWidget(self.adjustments_scroll_content)
        self._advanced_tuning_layout = QVBoxLayout(self.advanced_tuning_section)
        self._advanced_tuning_layout.setContentsMargins(0, 2, 0, 2)
        self._advanced_tuning_layout.setSpacing(6)
        self.advanced_tuning_section.setVisible(False)

        # Per-Monitor Display Peak Override (persisted per monitor; never mutates capture snapshot)
        peak_box = QWidget(self.advanced_tuning_section)
        peak_v = QVBoxLayout(peak_box)
        peak_v.setContentsMargins(0, 0, 0, 2)
        peak_v.setSpacing(2)
        peak_row = QHBoxLayout()
        peak_row.setContentsMargins(0, 0, 0, 0)
        peak_row.setSpacing(6)
        peak_lbl = QLabel("Display Peak", peak_box)
        peak_lbl.setMinimumWidth(115)
        peak_lbl.setToolTip(
            "Per-monitor display peak luminance (nits). Priority: Manual Override > Windows Reported > Estimated."
        )
        peak_row.addWidget(peak_lbl)

        self.display_peak_override_spin = QDoubleSpinBox(peak_box)
        self.display_peak_override_spin.setObjectName("displayPeakOverrideSpin")
        if hasattr(self.display_peak_override_spin, "setAccessibleName"):
            self.display_peak_override_spin.setAccessibleName("Display Peak Override (nits)")
        self.display_peak_override_spin.setRange(MIN_MANUAL_PEAK_NITS, MAX_MANUAL_PEAK_NITS)
        self.display_peak_override_spin.setSingleStep(10.0)
        self.display_peak_override_spin.setDecimals(0)
        self.display_peak_override_spin.setSuffix(" nits")
        self.display_peak_override_spin.setMinimumWidth(96)
        self.display_peak_override_spin.setKeyboardTracking(False)
        self.display_peak_override_spin.setToolTip(
            "Enter your monitor's peak luminance in nits (100–10,000) to override OS metadata or estimate for this display."
        )
        self.display_peak_override_spin.valueChanged.connect(self._on_display_peak_override_changed)
        peak_row.addWidget(self.display_peak_override_spin, 1)

        self.display_peak_reset_btn = QPushButton("Reset to Auto", peak_box)
        self.display_peak_reset_btn.setObjectName("displayPeakResetBtn")
        if hasattr(self.display_peak_reset_btn, "setAccessibleName"):
            self.display_peak_reset_btn.setAccessibleName("Reset Display Peak to Auto")
        self.display_peak_reset_btn.setToolTip(
            "Clear manual peak override and fall back to current Windows-reported peak or labeled estimate."
        )
        self.display_peak_reset_btn.clicked.connect(self._on_display_peak_reset_clicked)
        peak_row.addWidget(self.display_peak_reset_btn)
        peak_v.addLayout(peak_row)

        self.display_peak_source_label = QLabel("", peak_box)
        self.display_peak_source_label.setStyleSheet("font-size: 10px; color: #9BEBFF;")
        self.display_peak_source_label.setWordWrap(True)
        peak_v.addWidget(self.display_peak_source_label)
        self._advanced_tuning_layout.addWidget(peak_box)

        # Tone-Mapping Curve Operator Selector
        op_row = QHBoxLayout()
        op_row.addWidget(QLabel("Tone Curve:", self.adjustments_scroll_content))
        self.mode_combo = QComboBox(self.adjustments_scroll_content)
        for m_id in VALID_TONE_MAP_MODES:
            self.mode_combo.addItem(TONE_MAP_MODE_LABELS.get(m_id, m_id), m_id)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_combo_changed)
        op_row.addWidget(self.mode_combo, 1)
        adj_layout.addLayout(op_row)

        _ADVANCED_FIELDS = {"knee_start", "max_headroom", "midtone_balance", "highlight_desaturation"}
        # Build paired ResettableAquaSlider + QDoubleSpinBox rows for all tone-mapping controls
        for field_name, label_text, unit_sfx, lo, hi, step, decimals in STUDIO_CONTROL_METADATA:
            _is_adv = field_name in _ADVANCED_FIELDS
            row_w = QWidget(self.advanced_tuning_section if _is_adv else self.adjustments_scroll_content)
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(6)

            lbl = QLabel(label_text, row_w)
            lbl.setMinimumWidth(115)
            lbl.setToolTip(f"{label_text} (Double-click slider to reset to capture default)")
            row_l.addWidget(lbl)

            slider = ResettableAquaSlider(row_w)
            scale_mult = round(1.0 / step) if step < 1.0 else 1
            slider.setRange(int(round(lo * scale_mult)), int(round(hi * scale_mult)))
            slider.setProperty("scale_mult", float(scale_mult))
            slider.setProperty("field_name", field_name)
            row_l.addWidget(slider, 1)

            spin = QDoubleSpinBox(row_w)
            spin.setRange(lo, hi)
            spin.setSingleStep(step)
            spin.setDecimals(decimals)
            if unit_sfx:
                spin.setSuffix(unit_sfx)
            spin.setMinimumWidth(84)
            row_l.addWidget(spin)

            self.slider_controls[field_name] = slider
            self.spinbox_controls[field_name] = spin

            slider.valueChanged.connect(
                lambda val, fn=field_name, sm=float(scale_mult), sp=spin: self._on_slider_value_changed(
                    fn, float(val) / sm, sp
                )
            )
            slider.sliderReleased.connect(
                lambda fn=field_name: self._on_slider_released(fn)
            )
            slider.double_clicked.connect(
                lambda fn=field_name: self.reset_single_parameter(fn)
            )
            spin.valueChanged.connect(
                lambda val, fn=field_name, sm=float(scale_mult), sl=slider: self._on_spinbox_value_changed(
                    fn, float(val), sl, sm
                )
            )
            if _is_adv:
                self._advanced_tuning_layout.addWidget(row_w)
            else:
                adj_layout.addWidget(row_w)

            if field_name == "max_headroom":
                match_row = QWidget(self.advanced_tuning_section)
                match_l = QHBoxLayout(match_row)
                match_l.setContentsMargins(121, 0, 0, 2)
                match_l.setSpacing(6)
                self.match_display_peak_chk = QCheckBox("Match display peak", match_row)
                self.match_display_peak_chk.setObjectName("matchDisplayPeakCheckBox")
                if hasattr(self.match_display_peak_chk, "setAccessibleName"):
                    self.match_display_peak_chk.setAccessibleName("Match display peak")
                self.match_display_peak_chk.setToolTip(
                    "Opt-in: set Max Headroom to Display Peak / active SDR Paper White (clamped to 1.20x–25.0x). "
                    "Editing Max Headroom manually turns this off."
                )
                self.match_display_peak_chk.toggled.connect(self._on_match_display_peak_toggled)
                match_l.addWidget(self.match_display_peak_chk)
                self.match_display_peak_hint_label = QLabel("", match_row)
                self.match_display_peak_hint_label.setStyleSheet("font-size: 10px; color: #AEEFFF;")
                match_l.addWidget(self.match_display_peak_hint_label, 1)
                self._advanced_tuning_layout.addWidget(match_row)

        # Annotation White Nits control
        ann_row = QWidget(self.adjustments_scroll_content)
        ann_l = QHBoxLayout(ann_row)
        ann_l.setContentsMargins(0, 0, 0, 0)
        ann_l.setSpacing(6)
        ann_lbl = QLabel("Annotation Nits", ann_row)
        ann_lbl.setMinimumWidth(115)
        ann_l.addWidget(ann_lbl)
        self.annotation_nits_slider = ResettableAquaSlider(ann_row)
        self.annotation_nits_slider.setRange(int(MIN_ANNOTATION_WHITE_NITS), int(MAX_ANNOTATION_WHITE_NITS))
        ann_l.addWidget(self.annotation_nits_slider, 1)
        self.annotation_nits_spin = QDoubleSpinBox(ann_row)
        self.annotation_nits_spin.setRange(MIN_ANNOTATION_WHITE_NITS, MAX_ANNOTATION_WHITE_NITS)
        self.annotation_nits_spin.setSingleStep(10.0)
        self.annotation_nits_spin.setDecimals(0)
        self.annotation_nits_spin.setSuffix(" nits")
        self.annotation_nits_spin.setMinimumWidth(84)
        ann_l.addWidget(self.annotation_nits_spin)
        self.slider_controls["annotation_white_nits"] = self.annotation_nits_slider
        self.spinbox_controls["annotation_white_nits"] = self.annotation_nits_spin
        self.annotation_nits_slider.valueChanged.connect(
            lambda val: self.set_annotation_white_nits(float(val)) if not self._syncing_widgets else None
        )
        self.annotation_nits_spin.valueChanged.connect(
            lambda val: self.set_annotation_white_nits(float(val)) if not self._syncing_widgets else None
        )
        self._advanced_tuning_layout.addWidget(ann_row)
        adj_layout.addWidget(self.advanced_tuning_toggle_btn)
        adj_layout.addWidget(self.advanced_tuning_section)

        adj_layout.addStretch(1)
        self.adjustments_scroll.setWidget(self.adjustments_scroll_content)
        right_layout.addWidget(self.adjustments_scroll, 1)

        self.main_splitter.addWidget(self.right_panel)
        self.main_splitter.setStretchFactor(0, 3)
        self.main_splitter.setStretchFactor(1, 1)
        root_layout.addWidget(self.main_splitter, 1)

        # 4. Bottom Footer Action Bar (Undo/Redo, Reference Hold, Reset, Export Format, Export, Apply, Cancel)
        self.footer_frame = QFrame(self)
        self.footer_frame.setObjectName("AquaFooterFrame")
        footer_layout = QHBoxLayout(self.footer_frame)
        footer_layout.setContentsMargins(10, 6, 10, 6)
        footer_layout.setSpacing(8)

        self.undo_btn = QPushButton("Undo", self.footer_frame)
        self.undo_btn.setToolTip("Undo last tone-mapping adjustment (Ctrl+Z)")
        self.undo_btn.clicked.connect(self.undo_adjustment)
        footer_layout.addWidget(self.undo_btn)

        self.redo_btn = QPushButton("Redo", self.footer_frame)
        self.redo_btn.setToolTip("Redo tone-mapping adjustment (Ctrl+Y)")
        self.redo_btn.clicked.connect(self.redo_adjustment)
        footer_layout.addWidget(self.redo_btn)

        self.hold_ref_btn = QPushButton("Hold Reference (\\)", self.footer_frame)
        self.hold_ref_btn.setCheckable(True)
        self.hold_ref_btn.toggled.connect(self.set_reference_hold)
        footer_layout.addWidget(self.hold_ref_btn)

        self.reset_defaults_btn = QPushButton("Reset to Capture Defaults", self.footer_frame)
        self.reset_defaults_btn.clicked.connect(self.reset_to_capture_defaults)
        footer_layout.addWidget(self.reset_defaults_btn)

        footer_layout.addStretch(1)

        self.export_status_label = QLabel("", self.footer_frame)
        self.export_status_label.setStyleSheet("font-size: 11px; color: #9EFFD8;")
        footer_layout.addWidget(self.export_status_label)

        self.btn_retry_export_recovery = QPushButton("Retry Export Recovery", self.footer_frame)
        self.btn_retry_export_recovery.setObjectName("RetryExportRecoveryBtn")
        self.btn_retry_export_recovery.setStyleSheet(
            "QPushButton { background: rgba(215, 130, 20, 220); color: #FFFFFF; "
            "border: 1px solid rgba(255, 225, 160, 230); border-radius: 6px; padding: 3px 10px; font-weight: bold; } "
            "QPushButton:hover { background: rgba(235, 150, 30, 240); }"
        )
        self.btn_retry_export_recovery.setToolTip(
            "Retry pending export rollback/cleanup recovery while preserving any user-modified files"
        )
        self.btn_retry_export_recovery.setVisible(False)
        self.btn_retry_export_recovery.clicked.connect(self._on_retry_export_recovery_clicked)
        footer_layout.addWidget(self.btn_retry_export_recovery)

        footer_layout.addWidget(QLabel("Output:", self.footer_frame))
        self.export_format_combo = QComboBox(self.footer_frame)
        self._populate_export_format_combo()
        footer_layout.addWidget(self.export_format_combo)

        self.quick_export_btn = QPushButton("Quick Export", self.footer_frame)
        self.quick_export_btn.setObjectName("ExportBtn")
        self.quick_export_btn.setToolTip("Export immediately to your default save folder with a collision-safe timestamped name")
        self.quick_export_btn.clicked.connect(self._on_quick_export_button_clicked)
        footer_layout.addWidget(self.quick_export_btn)

        self.export_btn = QPushButton("Export As...", self.footer_frame)
        self.export_btn.setObjectName("ExportBtn")
        self.export_btn.setToolTip("Choose custom destination path and filename with paired .png + .exr/.jxr overwrite protection")
        self.export_btn.clicked.connect(self._on_export_button_clicked)
        footer_layout.addWidget(self.export_btn)

        self.open_export_folder_btn = QPushButton("Open Folder", self.footer_frame)
        self.open_export_folder_btn.setToolTip("Open the folder containing the most recent HDR Studio export")
        self.open_export_folder_btn.clicked.connect(self.open_last_export_folder)
        footer_layout.addWidget(self.open_export_folder_btn)

        self.apply_btn = QPushButton("Apply to Capture", self.footer_frame)
        self.apply_btn.setObjectName("ApplyBtn")
        self.apply_btn.clicked.connect(self._on_apply_button_clicked)
        footer_layout.addWidget(self.apply_btn)

        self.cancel_btn = QPushButton("Cancel", self.footer_frame)
        self.cancel_btn.clicked.connect(self.cancel_studio)
        footer_layout.addWidget(self.cancel_btn)

        root_layout.addWidget(self.footer_frame)

        # Keyboard shortcuts scoped to the Studio window
        self._shortcut_undo = QShortcut(QKeySequence("Ctrl+Z"), self)
        self._shortcut_undo.activated.connect(self.undo_adjustment)
        self._shortcut_redo = QShortcut(QKeySequence("Ctrl+Y"), self)
        self._shortcut_redo.activated.connect(self.redo_adjustment)

    def _populate_export_format_combo(self) -> None:
        if not self._has_qt_gui:
            return
        self.export_format_combo.clear()
        hdr_ok = self.document.can_export_genuine_hdr
        jxr_ok = is_jxr_codec_available()
        model = self.export_format_combo.model()

        for idx, fmt_id in enumerate(VALID_EXPORT_FORMATS):
            base_label = EXPORT_FORMAT_LABELS.get(fmt_id, fmt_id)
            enabled = True
            if fmt_id in HDR_CAPABLE_EXPORT_FORMATS and not hdr_ok:
                label = f"{base_label} [Unavailable — SDR Source]"
                enabled = False
            elif fmt_id in ("hdr_jxr", "dual_png_jxr") and not jxr_ok:
                label = f"{base_label} [Unavailable — Native Windows WIC Required]"
                enabled = False
            else:
                label = base_label
            self.export_format_combo.addItem(label, fmt_id)
            if not enabled and model is not None:
                item = model.item(idx)
                if item is not None:
                    item.setEnabled(False)

        # Default to dual_png_exr for genuine HDR captures or sdr_png for SDR
        default_fmt = "dual_png_exr" if hdr_ok else "sdr_png"
        idx_def = self.export_format_combo.findData(default_fmt)
        if idx_def >= 0:
            self.export_format_combo.setCurrentIndex(idx_def)

    def _refresh_preset_combo(self) -> None:
        if not self._has_qt_gui:
            return
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        for p in self.preset_store.list_all_presets():
            tag = " [Built-in]" if p.is_builtin else " [User]"
            self.preset_combo.addItem(f"{p.name}{tag}", p.preset_id)
        self.preset_combo.blockSignals(False)

    def set_diagnostics_expanded(self, expanded: bool) -> bool:
        want = bool(expanded)
        if hasattr(self, "diagnostics_toggle_btn"):
            self.diagnostics_toggle_btn.blockSignals(True)
            self.diagnostics_toggle_btn.setChecked(want)
            self.diagnostics_toggle_btn.setText("▾ Diagnostics & A/B Diff" if want else "▸ Diagnostics & A/B Diff")
            self.diagnostics_toggle_btn.blockSignals(False)
        if hasattr(self, "scope_stats_label"):
            self.scope_stats_label.setVisible(want)
        if hasattr(self, "ab_diff_label"):
            self.ab_diff_label.setVisible(want)
        return want

    def set_advanced_tuning_expanded(self, expanded: bool) -> bool:
        want = bool(expanded)
        if hasattr(self, "advanced_tuning_toggle_btn"):
            self.advanced_tuning_toggle_btn.blockSignals(True)
            self.advanced_tuning_toggle_btn.setChecked(want)
            self.advanced_tuning_toggle_btn.setText("▾ Advanced Tuning & Display Peak" if want else "▸ Advanced Tuning & Display Peak")
            self.advanced_tuning_toggle_btn.blockSignals(False)
        if hasattr(self, "advanced_tuning_section"):
            self.advanced_tuning_section.setVisible(want)
        return want

    def _sync_widgets_from_state(self) -> None:
        if not self._has_qt_gui or self._disposed:
            return
        self._syncing_widgets = True
        try:
            vm = self.ab_controller.view_mode
            self.view_single_a_btn.setChecked(vm == "single_a")
            self.view_single_b_btn.setChecked(vm == "single_b")
            self.view_split_ab_btn.setChecked(vm == "split_ab")

            slot_idx = 1 if self.ab_controller.active_slot == "B" else 0
            self.active_slot_combo.setCurrentIndex(slot_idx)
            self.link_exposure_chk.setChecked(self.ab_controller.link_exposure)
            self.clipping_overlay_chk.setChecked(self._show_clipping_overlay)
            self.hold_ref_btn.setChecked(self._reference_hold_active)
            self.ab_diff_label.setText(self.ab_controller.format_diff_summary())

            # Sync header badge, window title & per-monitor display peak override controls
            mp = self.monitor_profile
            cw_t = int(self.document.crop_metadata.crop_width)
            ch_t = int(self.document.crop_metadata.crop_height)
            mon_name_t = mp.friendly_name or mp.gdi_device_name
            expected_title = f"Prismwake HDR Studio — {cw_t}×{ch_t} Linear scRGB ({mon_name_t})"
            if self.windowTitle() != expected_title:
                self.setWindowTitle(expected_title)
            self.monitor_badge_label.setText(
                f"Display: {mp.gdi_device_name} • "
                f"SDR White: {mp.sdr_white_luminance_badge} • "
                f"Display Peak: {mp.peak_luminance_badge}"
            )
            tip_parts = [
                f"Monitor: {mp.friendly_name or mp.gdi_device_name}",
                f"Display Peak: {mp.peak_luminance_badge}",
            ]
            if mp.windows_reported_max_full_frame_nits is not None:
                tip_parts.append(
                    f"Windows Max Full-Frame: {mp.windows_reported_max_full_frame_nits:.0f} nits"
                )
            snap = self.document.monitor_profile_snapshot or {}
            if snap.get("peak_luminance_badge") and snap.get("peak_luminance_badge") != mp.peak_luminance_badge:
                tip_parts.append(f"Captured at: {snap.get('peak_luminance_badge')}")
            self.monitor_badge_label.setToolTip(" | ".join(tip_parts))

            if hasattr(self, "display_peak_override_spin"):
                self.display_peak_override_spin.blockSignals(True)
                self.display_peak_override_spin.setValue(float(mp.effective_peak_nits))
                self.display_peak_override_spin.blockSignals(False)
            if hasattr(self, "display_peak_reset_btn"):
                self.display_peak_reset_btn.setEnabled(mp.manual_peak_nits_override is not None)
            if hasattr(self, "display_peak_source_label"):
                src_text = f"Active: {mp.peak_luminance_badge}"
                if mp.windows_reported_max_full_frame_nits is not None:
                    src_text += f" • Full-Frame: {mp.windows_reported_max_full_frame_nits:.0f} nits"
                self.display_peak_source_label.setText(src_text)

            p = self.active_parameters
            m_idx = self.mode_combo.findData(p.mode)
            if m_idx >= 0:
                self.mode_combo.setCurrentIndex(m_idx)

            for field_name, _lbl, _sfx, _lo, _hi, step, _dec in STUDIO_CONTROL_METADATA:
                val = p.sdr_white_nits if field_name == "sdr_white_nits" else float(getattr(p, field_name))
                scale_mult = round(1.0 / step) if step < 1.0 else 1
                sl = self.slider_controls.get(field_name)
                sp = self.spinbox_controls.get(field_name)
                if sl is not None:
                    sl.blockSignals(True)
                    sl.setValue(int(round(val * scale_mult)))
                    sl.blockSignals(False)
                if sp is not None:
                    sp.blockSignals(True)
                    sp.setValue(val)
                    sp.blockSignals(False)

            if hasattr(self, "match_display_peak_chk"):
                self.match_display_peak_chk.blockSignals(True)
                self.match_display_peak_chk.setChecked(bool(p.match_display_peak))
                self.match_display_peak_chk.blockSignals(False)
            if hasattr(self, "match_display_peak_hint_label"):
                clamped_hr, raw_hr, was_clamped = mp.compute_matched_headroom(p.sdr_white_nits)
                if p.match_display_peak:
                    if was_clamped:
                        hint = f"Clamped {clamped_hr:.2f}x (raw {raw_hr:.2f}x)"
                    else:
                        hint = f"{mp.effective_peak_nits:.0f}/{p.sdr_white_nits:.0f} = {clamped_hr:.2f}x"
                    if p.mode == "aces_filmic":
                        hint += " (ACES fixed shoulder)"
                    self.match_display_peak_hint_label.setText(hint)
                else:
                    self.match_display_peak_hint_label.setText(
                        f"Auto ratio: {clamped_hr:.2f}x"
                    )

            ann_nits = float(self.document.annotation_reference_white_nits)
            self.annotation_nits_slider.blockSignals(True)
            self.annotation_nits_slider.setValue(int(round(ann_nits)))
            self.annotation_nits_slider.blockSignals(False)
            self.annotation_nits_spin.blockSignals(True)
            self.annotation_nits_spin.setValue(ann_nits)
            self.annotation_nits_spin.blockSignals(False)

            if self._last_render_result is not None:
                self.canvas_widget.set_rgb_frame(self._last_render_result.display_rgb_u8)
                sc = self._last_render_result.scope_analysis
                self.scope_graph_widget.set_scope_analysis(sc)
                if sc.has_hdr_data:
                    self.scope_stats_label.setText(
                        f"Mean: {sc.mean_luma_nits:.1f} nits | Image Peak Luma: {sc.max_luma_nits:.1f} nits | "
                        f"Max RGB: {sc.max_channel_nits:.1f} nits\n"
                        f"P50: {sc.p50_luma_nits:.1f} | P90: {sc.p90_luma_nits:.1f} | P99: {sc.p99_luma_nits:.1f} nits | "
                        f"Tone-Map Target: {sc.target_peak_nits:.0f} nits\n"
                        f">{sc.sdr_white_nits:.0f} nits (HDR): {sc.percent_above_sdr_white:.1f}% "
                        f"({sc.pixels_above_sdr_white:,} px) | "
                        f"SDR Output Clipped: {sc.percent_clipped_at_output:.1f}% ({sc.pixels_clipped_at_output:,} px)"
                    )
                else:
                    self.scope_stats_label.setText(sc.status_message)
        finally:
            self._syncing_widgets = False

    def _on_slider_value_changed(self, field_name: str, val: float, spin: Any) -> None:
        if self._syncing_widgets:
            return
        self._syncing_widgets = True
        try:
            spin.setValue(val)
        finally:
            self._syncing_widgets = False
        is_dragging = bool(self.slider_controls[field_name].isSliderDown())
        self.adjust_parameter(field_name, val, interactive_drag=is_dragging)

    def _on_slider_released(self, field_name: str) -> None:
        if self._syncing_widgets:
            return
        sp = self.spinbox_controls.get(field_name)
        if sp is not None:
            self.adjust_parameter(field_name, float(sp.value()), interactive_drag=False)

    def _on_spinbox_value_changed(self, field_name: str, val: float, slider: Any, scale_mult: float) -> None:
        if self._syncing_widgets:
            return
        self._syncing_widgets = True
        try:
            slider.setValue(int(round(val * scale_mult)))
        finally:
            self._syncing_widgets = False
        self.adjust_parameter(field_name, val, interactive_drag=False)

    def _on_display_peak_override_changed(self, val: float) -> None:
        if self._syncing_widgets:
            return
        try:
            self.set_display_peak_override(float(val))
        except OSError as exc:
            err_txt = f"Monitor profile save failed: {exc}"
            self.last_export_status_text = err_txt
            if err_txt not in self.history_warnings:
                self.history_warnings.append(err_txt)
            self._sync_widgets_from_state()
            if self._has_qt_gui and hasattr(self, "export_status_label"):
                try:
                    self.export_status_label.setText(err_txt)
                except RuntimeError:
                    pass

    def _on_display_peak_reset_clicked(self) -> None:
        if self._syncing_widgets:
            return
        try:
            self.reset_display_peak_to_auto()
        except OSError as exc:
            err_txt = f"Monitor profile save failed: {exc}"
            self.last_export_status_text = err_txt
            if err_txt not in self.history_warnings:
                self.history_warnings.append(err_txt)
            self._sync_widgets_from_state()
            if self._has_qt_gui and hasattr(self, "export_status_label"):
                try:
                    self.export_status_label.setText(err_txt)
                except RuntimeError:
                    pass

    def _on_match_display_peak_toggled(self, checked: bool) -> None:
        if self._syncing_widgets:
            return
        self.set_match_display_peak(bool(checked))

    def _on_mode_combo_changed(self, _idx: int) -> None:
        if self._syncing_widgets:
            return
        mode_id = str(self.mode_combo.currentData() or "sdr_exact_knee")
        self.adjust_parameter("mode", mode_id, interactive_drag=False)

    def _on_active_slot_combo_changed(self, _idx: int) -> None:
        if self._syncing_widgets:
            return
        slot = str(self.active_slot_combo.currentData() or "A")
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            self.ab_controller.set_active_slot(slot)
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
        self.render_preview_sync(is_proxy=False)

    def _on_link_exposure_toggled(self, checked: bool) -> None:
        if self._syncing_widgets:
            return
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            self._flush_pending_drag_locked()
            pre_snap = self._capture_edit_snapshot_locked()
            self.ab_controller.set_link_exposure(bool(checked))
            post_snap = self._capture_edit_snapshot_locked()
            if (
                post_snap.params_a != pre_snap.params_a
                or post_snap.params_b != pre_snap.params_b
            ):
                self._push_undo_operation_locked(
                    _StudioUndoOperation(
                        before=pre_snap,
                        after=post_snap,
                        target_slot=self.ab_controller.active_slot,
                        is_link_sync_edit=True,
                    )
                )
                self._edit_revision += 1
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
        self.render_preview_sync(is_proxy=False)

    def _on_canvas_split_dragged(self, ratio: float, interactive: bool) -> None:
        self.set_split_ratio(ratio, interactive_drag=interactive)

    def _on_zoom_fit_clicked(self) -> None:
        if self._has_qt_gui:
            self.zoom_fit_to_window((self.canvas_widget.width(), self.canvas_widget.height()))
            self.canvas_widget.update()

    def _on_zoom_100_clicked(self) -> None:
        self.zoom_100_percent()
        if self._has_qt_gui:
            self.canvas_widget.update()

    def _on_zoom_in_clicked(self) -> None:
        self.zoom_in()
        if self._has_qt_gui:
            self.canvas_widget.update()

    def _on_zoom_out_clicked(self) -> None:
        self.zoom_out()
        if self._has_qt_gui:
            self.canvas_widget.update()

    def _on_preset_combo_activated(self, idx: int) -> None:
        pid = self.preset_combo.itemData(idx)
        if pid:
            self.apply_preset(str(pid))

    def _on_save_preset_clicked(self) -> None:
        if not self._has_qt_gui:
            return
        name, ok = QInputDialog.getText(self, "Save Custom HDR Preset", "Preset Name:")
        if ok and name.strip():
            try:
                saved = self.preset_store.save_user_preset(name.strip(), self.active_parameters)
                self._refresh_preset_combo()
                idx = self.preset_combo.findData(saved.preset_id)
                if idx >= 0:
                    self.preset_combo.setCurrentIndex(idx)
            except Exception as exc:
                QMessageBox.warning(self, "Save Preset Failed", str(exc))

    def _on_rename_preset_clicked(self) -> None:
        if not self._has_qt_gui:
            return
        pid = str(self.preset_combo.currentData() or "")
        name, ok = QInputDialog.getText(self, "Rename User Preset", "New Preset Name:")
        if ok and name.strip():
            try:
                renamed = self.preset_store.rename_user_preset(pid, name.strip())
                self._refresh_preset_combo()
                idx = self.preset_combo.findData(renamed.preset_id)
                if idx >= 0:
                    self.preset_combo.setCurrentIndex(idx)
            except Exception as exc:
                QMessageBox.warning(self, "Rename Preset Failed", str(exc))

    def _on_delete_preset_clicked(self) -> None:
        if not self._has_qt_gui:
            return
        pid = str(self.preset_combo.currentData() or "")
        try:
            self.preset_store.delete_user_preset(pid)
            self._refresh_preset_combo()
        except Exception as exc:
            QMessageBox.warning(self, "Delete Preset Refused", str(exc))

    def _on_import_presets_clicked(self) -> None:
        if not self._has_qt_gui:
            return
        path_str, _ = QFileDialog.getOpenFileName(
            self, "Import HDR Studio Presets JSON", str(self.save_dir), "JSON Files (*.json)"
        )
        if path_str:
            try:
                self.preset_store.import_presets_json(Path(path_str))
                self._refresh_preset_combo()
            except Exception as exc:
                QMessageBox.warning(self, "Import Presets Failed", str(exc))

    def _on_export_presets_clicked(self) -> None:
        if not self._has_qt_gui:
            return
        path_str, _ = QFileDialog.getSaveFileName(
            self, "Export HDR Studio Presets JSON", str(self.save_dir / "hdr_presets.json"), "JSON Files (*.json)"
        )
        if path_str:
            try:
                self.preset_store.export_presets_json(Path(path_str))
            except Exception as exc:
                QMessageBox.warning(self, "Export Presets Failed", str(exc))

    def _on_quick_export_button_clicked(self) -> None:
        fmt = (
            str(self.export_format_combo.currentData() or "dual_png_exr")
            if self._has_qt_gui
            else "dual_png_exr"
        )
        try:
            self.quick_export_from_studio(fmt, async_mode=True)
        except Exception as exc:
            if self._has_qt_gui:
                QMessageBox.warning(self, "HDR Studio Quick Export Failed", str(exc))

    def _on_export_button_clicked(self) -> None:
        """
        Handles clicking `Export As...` (`self.export_btn`).
        Prompts `QFileDialog.getSaveFileName` for a destination path; if the user cancels,
        presses Esc, or closes the dialog (`not path_str`), performs a strict no-op without
        launching any worker, writing any files, or modifying `_last_export_dir`.
        """
        fmt = (
            str(self.export_format_combo.currentData() or "dual_png_exr")
            if self._has_qt_gui
            else "dual_png_exr"
        )
        chosen_path: Optional[Path] = None
        if self._has_qt_gui:
            default_ext = ".exr" if fmt in ("hdr_exr", "dual_png_exr") else (".jxr" if fmt in ("hdr_jxr", "dual_png_jxr") else ".png")
            default_file = self.save_dir / f"{self.screenshot_prefix}_studio{default_ext}"
            path_str, _ = QFileDialog.getSaveFileName(
                self,
                "Export from HDR Studio",
                str(default_file),
                "Dual HDR EXR + SDR PNG (*.exr *.png);;OpenEXR HDR Image (*.exr);;PNG Image (*.png);;Windows HDR JPEG XR (*.jxr)",
            )
            if not path_str or not str(path_str).strip():
                return
            chosen_path = Path(str(path_str).strip())
        else:
            next_dlg_path = getattr(self, "_next_save_dialog_path", None)
            self._next_save_dialog_path = None
            if next_dlg_path is None:
                default_ext = ".exr" if fmt in ("hdr_exr", "dual_png_exr") else (".jxr" if fmt in ("hdr_jxr", "dual_png_jxr") else ".png")
                default_file = self.save_dir / f"{self.screenshot_prefix}_studio{default_ext}"
                next_dlg_path, _ = QFileDialog.getSaveFileName(
                    None,
                    "Export from HDR Studio",
                    str(default_file),
                    "Dual HDR EXR + SDR PNG (*.exr *.png);;OpenEXR HDR Image (*.exr);;PNG Image (*.png);;Windows HDR JPEG XR (*.jxr)",
                )
            if not next_dlg_path or not str(next_dlg_path).strip():
                return
            chosen_path = Path(str(next_dlg_path).strip())
        try:
            self.export_as_from_studio(chosen_path, export_format=fmt, async_mode=True)
        except Exception as exc:
            if self._has_qt_gui:
                QMessageBox.warning(self, "HDR Studio Export Failed", str(exc))

    def open_last_export_folder(self) -> Path:
        target = self._last_export_dir if self._last_export_dir.exists() else self.save_dir
        target.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            try:
                import os as _os
                _os.startfile(str(target))  # type: ignore[attr-defined]
            except Exception:
                pass
        return target

    def _on_apply_button_clicked(self) -> None:
        try:
            self.apply_to_capture_overlay()
        except Exception as exc:
            err_txt = f"Apply failed: {exc}"
            self.last_export_status_text = err_txt
            if err_txt not in self.history_warnings:
                self.history_warnings.append(err_txt)
            if self._has_qt_gui:
                if hasattr(self, "export_status_label"):
                    try:
                        self.export_status_label.setText(err_txt)
                    except RuntimeError:
                        pass
                QMessageBox.warning(self, "HDR Studio — Apply Failed", str(exc))
            return
        if self._has_qt_gui:
            self.accept()

    def _restore_committed_session_locked(self) -> None:
        """
        Restores both A/B slots, `self.document`, and undo/redo history back to the last
        committed session boundary (pre-Studio or last Apply) without touching per-monitor
        display peak overrides.
        """
        self._drag_undo_snapshot = None
        self._drag_target_slot = None
        self._undo_stack.clear()
        self._redo_stack.clear()
        snap = self._committed_ab_snapshot
        resolved_a = self._resolve_params_for_current_profile(snap.params_a)
        resolved_b = self._resolve_params_for_current_profile(snap.params_b)
        self.ab_controller.restore_state(
            params_a=resolved_a,
            preset_a_name=snap.preset_a_name,
            params_b=resolved_b,
            preset_b_name=snap.preset_b_name,
            link_exposure=snap.link_exposure,
            active_slot=snap.active_slot,
            view_mode=self._committed_view_mode,
        )
        self.document.update_tone_map_parameters(
            self._committed_params, regenerate_preview=False
        )
        self.document.annotation_reference_white_nits = self._committed_annotation_white_nits

    def cancel_studio(self) -> None:
        """
        Cancels unapplied HDR Studio adjustments, restoring `self.document` and both A/B
        slots to the committed session boundary without overwriting capture settings on
        `SnipOverlayWindow`.
        """
        with self._lock:
            self._cancelled_by_user = True
            if not self._applied_to_overlay:
                self._restore_committed_session_locked()
        if self._has_qt_gui:
            self.reject()
        else:
            self.close()

    def reject(self) -> None:  # type: ignore[override]
        with self._lock:
            from_close_event = self._close_event_depth > 0
            if not from_close_event:
                self._cancelled_by_user = True
                if not self._applied_to_overlay:
                    self._restore_committed_session_locked()
                self._dispose_workers_locked()
        if not from_close_event:
            self._unsubscribe_from_monitor_manager()
        if self._has_qt_gui:
            super().reject()

    def keyPressEvent(self, event: Any) -> None:
        if self._has_qt_gui:
            k = event.key()
            if k in (Qt.Key.Key_Backslash, Qt.Key.Key_Space) and not event.isAutoRepeat():
                self.set_reference_hold(True)
                event.accept()
                return
            if k == Qt.Key.Key_Escape:
                self.cancel_studio()
                event.accept()
                return
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event: Any) -> None:
        if self._has_qt_gui:
            k = event.key()
            if k in (Qt.Key.Key_Backslash, Qt.Key.Key_Space) and not event.isAutoRepeat():
                self.set_reference_hold(False)
                event.accept()
                return
            super().keyReleaseEvent(event)

    def register_durable_export_callback(
        self,
        callback: Callable[[DualExportResult], None],
    ) -> None:
        """
        Registers a widget-lifetime-independent callback invoked once when a started
        background export commits, even if `HdrStudioWindow` was closed mid-export.
        """
        with self._lock:
            if callback not in self._durable_export_callbacks:
                self._durable_export_callbacks.append(callback)

    def closeEvent(self, event: Any) -> None:
        with self._lock:
            if not self._disposed:
                self._active_params_at_close = self.ab_controller.active_params.clamped()
                self._annotations_at_close = HdrCaptureDocument.serialize_annotations_snapshot(
                    self.document.annotations_snapshot
                )
                self._ann_white_nits_at_close = float(self.document.annotation_reference_white_nits)
                if not self._applied_to_overlay:
                    self._restore_committed_session_locked()
                self._dispose_workers_locked()
        self._unsubscribe_from_monitor_manager()
        if self._has_qt_gui:
            with self._lock:
                self._close_event_depth += 1
            try:
                super().closeEvent(event)
            finally:
                with self._lock:
                    self._close_event_depth = max(0, self._close_event_depth - 1)

    # ------------------------------------------------------------------
    # Computational & State Methods
    # ------------------------------------------------------------------

    def _rebuild_composited_linear_source(self) -> None:
        with self._lock:
            if self.document.can_export_genuine_hdr and self.document.linear_rgb is not None:
                if self.document.annotations_snapshot:
                    self._composited_linear_scrgb = composite_annotations_linear_scrgb(
                        self.document.linear_rgb,
                        self.document.annotations_snapshot,
                        annotation_white_nits=self.document.annotation_reference_white_nits,
                        crop_origin_xy=(
                            float(self.document.crop_metadata.crop_x),
                            float(self.document.crop_metadata.crop_y),
                        ),
                        target_dtype=np.float32,
                    )
                else:
                    self._composited_linear_scrgb = self.document.linear_rgb
            else:
                self._composited_linear_scrgb = None

    @property
    def is_disposed(self) -> bool:
        with self._lock:
            return self._disposed

    @property
    def zoom_mode(self) -> str:
        return self._zoom_mode

    @property
    def zoom_factor(self) -> float:
        return self._zoom_factor

    @property
    def pan_offset_xy(self) -> Tuple[float, float]:
        return self._pan_offset_xy

    @property
    def reference_hold_active(self) -> bool:
        return self._reference_hold_active

    @property
    def show_clipping_overlay(self) -> bool:
        return self._show_clipping_overlay

    @property
    def scope_roi(self) -> Optional[Tuple[int, int, int, int]]:
        return self._scope_roi

    @property
    def adjustments_panel_visible(self) -> bool:
        return self._adjustments_panel_visible

    @property
    def scopes_panel_visible(self) -> bool:
        return self._scopes_panel_visible

    @property
    def last_render_result(self) -> Optional[StudioPreviewRenderResult]:
        with self._lock:
            return self._last_render_result

    @property
    def current_preview_u8(self) -> np.ndarray:
        res = self.render_preview_sync(is_proxy=False)
        return res.display_rgb_u8

    @property
    def is_export_in_progress(self) -> bool:
        with self._lock:
            return bool(self._export_in_progress)

    @property
    def last_export_folder(self) -> Path:
        with self._lock:
            return Path(self._last_export_dir)

    @property
    def peak_provenance_badge_text(self) -> str:
        if self.monitor_profile is not None:
            return f"Display Peak: {self.monitor_profile.peak_luminance_badge}"
        prof = self.document.monitor_profile_snapshot or {}
        if prof.get("peak_luminance_badge"):
            return f"Display Peak: {prof['peak_luminance_badge']}"
        src = str(prof.get("peak_luminance_source", "estimated"))
        label = (
            "Manual Override"
            if src == "manual_override"
            else ("Windows Reported" if src == "windows_reported" else "Estimated")
        )
        nits = int(round(float(prof.get("effective_peak_nits", 1000.0))))
        return f"Display Peak: {nits} nits ({label})"

    @property
    def current_scope_analysis(self) -> HdrScopeAnalysis:
        with self._lock:
            if self._last_render_result is not None:
                return self._last_render_result.scope_analysis
            return HdrScopeAnalysis.empty(
                sdr_white_nits=self.active_parameters.sdr_white_nits,
                target_peak_nits=self.active_parameters.target_peak_nits,
            )

    @property
    def active_parameters(self) -> ToneMapParameters:
        with self._lock:
            if self._reference_hold_active:
                return self.document.capture_default_tone_map_params
            return self.ab_controller.active_params

    def zoom_fit_to_window(self, viewport_size: Tuple[int, int] = (960, 600)) -> float:
        with self._lock:
            self._zoom_mode = "fit"
            self._pan_offset_xy = (0.0, 0.0)
            vw = max(64, int(viewport_size[0]))
            vh = max(64, int(viewport_size[1]))
            iw = max(1, int(self.document.crop_metadata.crop_width))
            ih = max(1, int(self.document.crop_metadata.crop_height))
            self._zoom_factor = float(min(vw / float(iw), vh / float(ih)))
            if self._has_qt_gui:
                self.canvas_widget.update()
            return self._zoom_factor

    def zoom_100_percent(self) -> float:
        with self._lock:
            self._zoom_mode = "manual"
            self._zoom_factor = 1.0
            if self._has_qt_gui:
                self.canvas_widget.update()
            return self._zoom_factor

    def set_zoom_factor(self, factor: float) -> float:
        with self._lock:
            self._zoom_mode = "manual"
            self._zoom_factor = float(max(0.10, min(8.00, float(factor))))
            if self._has_qt_gui:
                self.canvas_widget.update()
            return self._zoom_factor

    def zoom_in(self) -> float:
        return self.set_zoom_factor(self._zoom_factor * 1.25)

    def zoom_out(self) -> float:
        return self.set_zoom_factor(self._zoom_factor * 0.80)

    def set_pan_offset(self, pan_x: float, pan_y: float) -> Tuple[float, float]:
        with self._lock:
            self._pan_offset_xy = (float(pan_x), float(pan_y))
            if self._has_qt_gui:
                self.canvas_widget.update()
            return self._pan_offset_xy

    def set_reference_hold(self, hold_active: bool) -> StudioPreviewRenderResult:
        with self._lock:
            self._reference_hold_active = bool(hold_active)
            return self.render_preview_sync(is_proxy=False)

    def set_show_clipping_overlay(self, enabled: bool) -> StudioPreviewRenderResult:
        with self._lock:
            self._show_clipping_overlay = bool(enabled)
            return self.render_preview_sync(is_proxy=False)

    def set_scope_roi(self, roi: Optional[Tuple[int, int, int, int]]) -> HdrScopeAnalysis:
        with self._lock:
            self._scope_roi = roi
            res = self.render_preview_sync(is_proxy=False)
            return res.scope_analysis

    def set_adjustments_panel_visible(self, visible: bool) -> bool:
        self._adjustments_panel_visible = bool(visible)
        if self._has_qt_gui:
            self.adjustments_scroll.setVisible(self._adjustments_panel_visible)
            self.right_panel.setVisible(self._adjustments_panel_visible or self._scopes_panel_visible)
        return self._adjustments_panel_visible

    def set_scopes_panel_visible(self, visible: bool) -> bool:
        self._scopes_panel_visible = bool(visible)
        if self._has_qt_gui:
            self.scopes_container.setVisible(self._scopes_panel_visible)
            self.right_panel.setVisible(self._adjustments_panel_visible or self._scopes_panel_visible)
        return self._scopes_panel_visible

    def to_layout_state_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "view_mode": self.ab_controller.view_mode,
                "split_ratio": round(self.ab_controller.split_ratio, 4),
                "link_exposure": self.ab_controller.link_exposure,
                "zoom_mode": self._zoom_mode,
                "zoom_factor": round(self._zoom_factor, 4),
                "show_clipping_overlay": self._show_clipping_overlay,
                "adjustments_panel_visible": self._adjustments_panel_visible,
                "scopes_panel_visible": self._scopes_panel_visible,
            }

    def restore_layout_state_dict(self, state: Mapping[str, Any]) -> None:
        with self._lock:
            if "view_mode" in state and state["view_mode"] in VALID_AB_VIEW_MODES:
                self.ab_controller.set_view_mode(str(state["view_mode"]))
            if "split_ratio" in state:
                self.ab_controller.set_split_ratio(float(state["split_ratio"]))
            if "link_exposure" in state:
                self.ab_controller.set_link_exposure(bool(state["link_exposure"]))
            if "zoom_mode" in state and state["zoom_mode"] in ("fit", "manual"):
                self._zoom_mode = str(state["zoom_mode"])
            if "zoom_factor" in state:
                self._zoom_factor = float(max(0.10, min(8.00, float(state["zoom_factor"]))))
            if "show_clipping_overlay" in state:
                self._show_clipping_overlay = bool(state["show_clipping_overlay"])
            if "adjustments_panel_visible" in state:
                self.set_adjustments_panel_visible(bool(state["adjustments_panel_visible"]))
            if "scopes_panel_visible" in state:
                self.set_scopes_panel_visible(bool(state["scopes_panel_visible"]))
            self.render_preview_sync(is_proxy=False)

    def _capture_edit_snapshot_locked(self) -> _StudioEditSnapshot:
        return _StudioEditSnapshot(
            params_a=self.ab_controller.params_a.clamped(),
            preset_a_name=str(self.ab_controller.preset_a_name),
            params_b=self.ab_controller.params_b.clamped(),
            preset_b_name=str(self.ab_controller.preset_b_name),
            active_slot=str(self.ab_controller.active_slot),
            link_exposure=bool(self.ab_controller.link_exposure),
        )

    @staticmethod
    def _snapshots_differ(a: _StudioEditSnapshot, b: _StudioEditSnapshot) -> bool:
        return (
            a.params_a != b.params_a
            or a.params_b != b.params_b
            or a.preset_a_name != b.preset_a_name
            or a.preset_b_name != b.preset_b_name
        )

    def _push_undo_operation_locked(self, op: _StudioUndoOperation) -> None:
        self._undo_stack.append(op)
        if len(self._undo_stack) > 64:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _flush_pending_drag_locked(self) -> None:
        if self._drag_undo_snapshot is None:
            return
        origin = self._drag_undo_snapshot
        drag_slot = self._drag_target_slot
        self._drag_undo_snapshot = None
        self._drag_target_slot = None
        post = self._capture_edit_snapshot_locked()
        if self._snapshots_differ(origin, post):
            self._push_undo_operation_locked(
                _StudioUndoOperation(before=origin, after=post, target_slot=drag_slot)
            )

    def _resolve_params_for_current_profile(
        self,
        params: ToneMapParameters,
        profile: Optional[MonitorHdrProfile] = None,
    ) -> ToneMapParameters:
        """
        Derives effective `max_headroom` for any slot with `match_display_peak=True` from
        the active display profile's `effective_peak_nits` and that slot's `sdr_white_nits`
        using `MonitorHdrProfile.compute_matched_headroom`. Manual slots (`match_display_peak=False`)
        are returned clamped and unmodified.
        """
        clamped = params.clamped()
        if not clamped.match_display_peak:
            return clamped
        prof = profile or self.monitor_profile
        clamped_hr, _raw, _was_clamped = prof.compute_matched_headroom(clamped.sdr_white_nits)
        if abs(clamped.max_headroom - clamped_hr) <= 1e-9:
            return clamped
        return clamped.with_changes(max_headroom=clamped_hr, match_display_peak=True)

    def _sync_matched_slots_locked(self, *, bump_revision: bool = False) -> bool:
        """Synchronizes matched A/B slots against `self.monitor_profile` while preserving manual slots."""
        slot_changed = False
        for slot_key in ("A", "B"):
            slot_p = self.ab_controller.params_b if slot_key == "B" else self.ab_controller.params_a
            if not slot_p.match_display_peak:
                continue
            resolved_p = self._resolve_params_for_current_profile(slot_p)
            if resolved_p != slot_p:
                p_name = (
                    self.ab_controller.preset_b_name
                    if slot_key == "B"
                    else self.ab_controller.preset_a_name
                )
                self.ab_controller.set_slot_params(slot_key, resolved_p, preset_name=p_name)
                slot_changed = True
        if slot_changed:
            if bump_revision:
                self._edit_revision += 1
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
        return slot_changed

    def _refresh_monitor_profile_if_stale_locked(self, *, bump_revision: bool = False) -> bool:
        """
        O(1) revision check against `self.monitor_manager`. When the manager's revision has
        advanced, re-resolves `self.monitor_profile` (leaving `document.monitor_profile_snapshot`
        immutable) and re-derives any matched A/B slot headroom. Never queries OS display APIs.
        """
        mgr_rev = int(getattr(self.monitor_manager, "revision", 0))
        if mgr_rev == self._monitor_manager_revision:
            return False
        next_prof = self.monitor_manager.resolve_profile_for_capture(self.document)
        profile_changed = next_prof != self.monitor_profile
        self.monitor_profile = next_prof
        self._monitor_manager_revision = mgr_rev
        slots_changed = self._sync_matched_slots_locked(bump_revision=bump_revision)
        return profile_changed or slots_changed

    def _subscribe_to_monitor_manager(self) -> None:
        if self._monitor_profile_unsub is not None:
            return
        if not hasattr(self.monitor_manager, "subscribe"):
            return
        weak_self = weakref.ref(self)
        unsub_holder: List[Optional[Callable[[], None]]] = [None]

        def _on_mgr_change(_event: Any) -> None:
            st = weak_self()
            if st is None or st.is_disposed:
                unsub_fn = unsub_holder[0]
                if unsub_fn is not None:
                    try:
                        unsub_fn()
                    except Exception:
                        pass
                return
            if st._updating_monitor_override:
                return
            on_gui_thread = threading.get_ident() == st._gui_thread_ident
            if st._has_qt_gui and not on_gui_thread:
                st.refresh_monitor_profile_binding(render=False)
                if hasattr(st, "_signal_relay"):
                    try:
                        st._signal_relay.profile_changed.emit()
                    except RuntimeError:
                        pass
            else:
                st.refresh_monitor_profile_binding(render=True)

        unsub = self.monitor_manager.subscribe(_on_mgr_change)
        unsub_holder[0] = unsub
        self._monitor_profile_unsub = unsub

    def _unsubscribe_from_monitor_manager(self) -> None:
        unsub = getattr(self, "_monitor_profile_unsub", None)
        self._monitor_profile_unsub = None
        if unsub is not None:
            try:
                unsub()
            except Exception:
                pass

    def _on_monitor_profile_changed_main_thread(self) -> None:
        with self._lock:
            if self._disposed:
                return
            self._refresh_monitor_profile_if_stale_locked(bump_revision=False)
        self.render_preview_sync(is_proxy=False)

    def refresh_monitor_profile_binding(self, *, render: bool = False) -> bool:
        """
        Synchronizes this Studio window with the latest live display profile from
        `self.monitor_manager` (including HDR toggles, peak changes, and monitor replacements)
        while preserving `document.monitor_profile_snapshot` as immutable capture provenance.
        """
        with self._lock:
            if self._disposed:
                return False
            next_prof = self.monitor_manager.resolve_profile_for_capture(self.document)
            profile_changed = next_prof != self.monitor_profile
            self.monitor_profile = next_prof
            self._monitor_manager_revision = int(getattr(self.monitor_manager, "revision", 0))
            slots_changed = self._sync_matched_slots_locked(bump_revision=False)
            changed = profile_changed or slots_changed
        if changed and render:
            self.render_preview_sync(is_proxy=False)
        return changed

    def set_parameters(
        self,
        new_params: ToneMapParameters,
        *,
        slot: Optional[str] = None,
        preset_name: str = "Custom",
        interactive_drag: bool = False,
        record_undo: bool = True,
        async_render: bool = False,
    ) -> Optional[StudioPreviewRenderResult]:
        with self._lock:
            if self._disposed:
                return None
            self._refresh_monitor_profile_if_stale_locked()
            target_slot = (slot or self.ab_controller.active_slot).upper()
            pre_snap = self._capture_edit_snapshot_locked()
            if interactive_drag:
                if self._drag_undo_snapshot is None:
                    self._drag_undo_snapshot = pre_snap
                    self._drag_target_slot = target_slot
            resolved = self._resolve_params_for_current_profile(new_params)
            self._edit_revision += 1
            self.ab_controller.set_slot_params(target_slot, resolved, preset_name=preset_name)
            post_snap = self._capture_edit_snapshot_locked()
            if not interactive_drag:
                drag_origin = self._drag_undo_snapshot
                drag_slot = self._drag_target_slot
                self._drag_undo_snapshot = None
                self._drag_target_slot = None
                if record_undo:
                    undo_origin = drag_origin if drag_origin is not None else pre_snap
                    op_slot = drag_slot if drag_origin is not None else target_slot
                    if self._snapshots_differ(undo_origin, post_snap):
                        self._push_undo_operation_locked(
                            _StudioUndoOperation(
                                before=undo_origin,
                                after=post_snap,
                                target_slot=op_slot,
                            )
                        )
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            if async_render:
                self.schedule_preview_render_async(is_proxy=interactive_drag)
                return self._last_render_result
            return self.render_preview_sync(is_proxy=interactive_drag)

    def set_parameter(self, field_name: str, value: Any, **kwargs: Any) -> Any:
        return self.adjust_parameter(field_name, value, **kwargs)

    def matched_headroom_info(
        self, sdr_white_nits: Optional[float] = None
    ) -> Tuple[float, float, bool]:
        """
        Returns `(clamped_headroom, raw_ratio, was_clamped)` for the active monitor's
        effective display peak divided by the active (or specified) SDR paper white.
        """
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            eff_sdr = (
                float(sdr_white_nits)
                if sdr_white_nits is not None
                else float(self.active_parameters.sdr_white_nits)
            )
            return self.monitor_profile.compute_matched_headroom(eff_sdr)

    def set_display_peak_override(
        self, peak_nits: Optional[float]
    ) -> MonitorHdrProfile:
        """
        Sets or clears (`peak_nits=None`) the per-monitor manual display peak override via
        `MonitorProfileManager.set_manual_peak_nits_override`. Leaves the capture's original
        `document.monitor_profile_snapshot` immutable. If either A/B slot has
        `match_display_peak=True`, dynamically updates that slot's `max_headroom` and re-renders.
        """
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            self._updating_monitor_override = True
            try:
                updated_prof = self.monitor_manager.set_manual_peak_nits_override(
                    self.monitor_profile.monitor_id, peak_nits
                )
            except Exception:
                # Keep Studio widgets synchronized with the rolled-back live profile
                self.monitor_profile = self.monitor_manager.resolve_profile_for_capture(self.document)
                self._monitor_manager_revision = int(getattr(self.monitor_manager, "revision", 0))
                if self._has_qt_gui:
                    self._sync_widgets_from_state()
                raise
            finally:
                self._updating_monitor_override = False
            self.monitor_profile = updated_prof
            self._monitor_manager_revision = int(getattr(self.monitor_manager, "revision", 0))
            self._sync_matched_slots_locked(bump_revision=True)
            self.render_preview_sync(is_proxy=False)
            return updated_prof

    def reset_display_peak_to_auto(self) -> MonitorHdrProfile:
        """Clears the per-monitor manual display peak override (falls back to OS report or estimate)."""
        return self.set_display_peak_override(None)

    def set_match_display_peak(
        self,
        enabled: bool,
        *,
        slot: Optional[str] = None,
        record_undo: bool = True,
    ) -> Optional[StudioPreviewRenderResult]:
        """
        Toggles opt-in `match_display_peak` on the target slot (default: active slot).
        When enabled, sets `max_headroom = clamped(effective_display_peak_nits / active_sdr_white_nits)`.
        When disabled, keeps the current `max_headroom` value for manual editing.
        """
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            target_slot = (slot or self.ab_controller.active_slot).upper()
            cur = self.ab_controller.params_b if target_slot == "B" else self.ab_controller.params_a
            if enabled:
                clamped_hr, _raw, _clamped = self.monitor_profile.compute_matched_headroom(cur.sdr_white_nits)
                updated = cur.with_changes(match_display_peak=True, max_headroom=clamped_hr)
            else:
                updated = cur.with_changes(match_display_peak=False)
            return self.set_parameters(
                updated,
                slot=target_slot,
                preset_name="Custom",
                interactive_drag=False,
                record_undo=record_undo,
            )

    def adjust_parameter(
        self,
        field_name: str,
        value: Any,
        *,
        interactive_drag: bool = False,
        async_render: bool = False,
    ) -> Optional[StudioPreviewRenderResult]:
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            cur = self.ab_controller.active_params
            changes: Dict[str, Any] = {field_name: value}
            if field_name == "max_headroom" and cur.match_display_peak:
                # Manual Max Headroom edit predictably disengages Match display peak
                changes["match_display_peak"] = False
            elif field_name == "match_display_peak":
                if bool(value):
                    clamped_hr, _raw, _clamped = self.monitor_profile.compute_matched_headroom(
                        cur.sdr_white_nits
                    )
                    changes["max_headroom"] = clamped_hr
            updated = cur.with_changes(**changes)
            if field_name in ("sdr_white_nits", "white_scale") and updated.match_display_peak:
                clamped_hr, _raw, _clamped = self.monitor_profile.compute_matched_headroom(
                    updated.sdr_white_nits
                )
                updated = updated.with_changes(max_headroom=clamped_hr, match_display_peak=True)
            return self.set_parameters(
                updated,
                preset_name="Custom",
                interactive_drag=interactive_drag,
                record_undo=not interactive_drag,
                async_render=async_render,
            )

    def step_parameter(
        self,
        field_name: str,
        direction: int,
        *,
        coarse: bool = False,
    ) -> Optional[StudioPreviewRenderResult]:
        if field_name not in PARAMETER_STEP_SPECS:
            raise KeyError(f"Unsupported steppable parameter: {field_name!r}")
        lo, hi, fine_step, coarse_step = PARAMETER_STEP_SPECS[field_name]
        step = coarse_step if coarse else fine_step
        delta = float(direction) * step
        cur = self.ab_controller.active_params
        cur_val = cur.sdr_white_nits if field_name == "sdr_white_nits" else float(getattr(cur, field_name))
        next_val = max(lo, min(hi, round(cur_val + delta, 4)))
        return self.adjust_parameter(field_name, next_val, interactive_drag=False)

    def reset_single_parameter(self, field_name: str) -> Optional[StudioPreviewRenderResult]:
        with self._lock:
            cap_def = self.document.capture_default_tone_map_params
            def_val = (
                cap_def.sdr_white_nits
                if field_name == "sdr_white_nits"
                else getattr(cap_def, field_name)
            )
            return self.adjust_parameter(field_name, def_val, interactive_drag=False)

    def reset_to_capture_defaults(self) -> StudioPreviewRenderResult:
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            self._flush_pending_drag_locked()
            pre_snap = self._capture_edit_snapshot_locked()
            target_slot = self.ab_controller.active_slot
            cap_def = self._resolve_params_for_current_profile(
                self.document.reset_tone_map_to_capture_defaults(regenerate_preview=False)
            )
            self._edit_revision += 1
            self.ab_controller.set_slot_params(
                target_slot, cap_def, preset_name="Capture Default"
            )
            post_snap = self._capture_edit_snapshot_locked()
            if self._snapshots_differ(pre_snap, post_snap):
                self._push_undo_operation_locked(
                    _StudioUndoOperation(before=pre_snap, after=post_snap, target_slot=target_slot)
                )
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            return self.render_preview_sync(is_proxy=False)

    def _replay_operation_locked(self, op: _StudioUndoOperation, *, is_undo: bool) -> None:
        """
        Replays an immutable `_StudioUndoOperation` in the undo (`op.before`) or redo
        (`op.after`) direction using what the original edit actually changed rather than
        inferring deltas from the current live pair:
          - Link-sync edits restore the independent pair & unlink on Undo, and re-sync &
            re-link on Redo.
          - Non-EV edits (`not a_ev_changed and not b_ev_changed`) always preserve both
            live exposure values.
          - Independent EV edits replayed while linked propagate the originally edited
            slot's numeric endpoint to both slots regardless of active-view switches.
          - Linked numeric edits (`a_ev_changed and b_ev_changed`) restore both sides
            even after unlinking.
        """
        cur_snap = self._capture_edit_snapshot_locked()
        target = op.before if is_undo else op.after
        resolved_a = self._resolve_params_for_current_profile(target.params_a)
        resolved_b = self._resolve_params_for_current_profile(target.params_b)

        if op.is_link_sync_edit:
            target_link: Optional[bool] = bool(target.link_exposure)
            if target_link and abs(resolved_a.exposure_ev - resolved_b.exposure_ev) > 1e-9:
                if op.target_slot == "B":
                    resolved_a = resolved_a.with_changes(exposure_ev=resolved_b.exposure_ev)
                else:
                    resolved_b = resolved_b.with_changes(exposure_ev=resolved_a.exposure_ev)
        else:
            target_link = None
            a_ev = op.a_ev_changed
            b_ev = op.b_ev_changed
            if not a_ev:
                resolved_a = resolved_a.with_changes(exposure_ev=cur_snap.params_a.exposure_ev)
            if not b_ev:
                resolved_b = resolved_b.with_changes(exposure_ev=cur_snap.params_b.exposure_ev)
            if self.ab_controller.link_exposure:
                if a_ev and not b_ev:
                    resolved_b = resolved_b.with_changes(exposure_ev=resolved_a.exposure_ev)
                elif b_ev and not a_ev:
                    resolved_a = resolved_a.with_changes(exposure_ev=resolved_b.exposure_ev)
                elif a_ev and b_ev and abs(resolved_a.exposure_ev - resolved_b.exposure_ev) > 1e-9:
                    auth_slot = op.target_slot if op.target_slot in ("A", "B") else self.ab_controller.active_slot
                    if auth_slot == "B":
                        resolved_a = resolved_a.with_changes(exposure_ev=resolved_b.exposure_ev)
                    else:
                        resolved_b = resolved_b.with_changes(exposure_ev=resolved_a.exposure_ev)

        self._edit_revision += 1
        self.ab_controller.restore_state(
            params_a=resolved_a,
            preset_a_name=target.preset_a_name,
            params_b=resolved_b,
            preset_b_name=target.preset_b_name,
            link_exposure=target_link,
        )
        self.document.update_tone_map_parameters(
            self.ab_controller.active_params, regenerate_preview=False
        )
        self.render_preview_sync(is_proxy=False)

    def undo_adjustment(self) -> bool:
        with self._lock:
            self._flush_pending_drag_locked()
            if not self._undo_stack:
                return False
            self._refresh_monitor_profile_if_stale_locked()
            op = self._undo_stack.pop()
            self._redo_stack.append(op)
            self._replay_operation_locked(op, is_undo=True)
            return True

    def redo_adjustment(self) -> bool:
        with self._lock:
            if not self._redo_stack:
                return False
            self._drag_undo_snapshot = None
            self._drag_target_slot = None
            self._refresh_monitor_profile_if_stale_locked()
            op = self._redo_stack.pop()
            self._undo_stack.append(op)
            self._replay_operation_locked(op, is_undo=False)
            return True

    def apply_preset(
        self,
        preset_id_or_name: str,
        *,
        slot: Optional[str] = None,
    ) -> ToneMapParameters:
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            preset = self.preset_store.get_preset(preset_id_or_name)
            if preset is None:
                raise KeyError(f"Preset {preset_id_or_name!r} not found.")
            self._flush_pending_drag_locked()
            pre_snap = self._capture_edit_snapshot_locked()
            target_slot = (slot or self.ab_controller.active_slot).upper()
            applied = self.ab_controller.apply_preset_to_slot(
                target_slot,
                preset,
                capture_white_scale=self.document.detected_white_scale,
            )
            resolved_applied = self._resolve_params_for_current_profile(applied)
            if resolved_applied != applied:
                applied = resolved_applied
                self.ab_controller.set_slot_params(target_slot, applied, preset_name=preset.name)
            self._edit_revision += 1
            post_snap = self._capture_edit_snapshot_locked()
            if self._snapshots_differ(pre_snap, post_snap):
                self._push_undo_operation_locked(
                    _StudioUndoOperation(before=pre_snap, after=post_snap, target_slot=target_slot)
                )
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            self.render_preview_sync(is_proxy=False)
            return applied

    def set_view_mode(self, mode: str) -> StudioPreviewRenderResult:
        with self._lock:
            self.ab_controller.set_view_mode(mode)
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            return self.render_preview_sync(is_proxy=False)

    def set_split_ratio(self, ratio: float, *, interactive_drag: bool = False) -> StudioPreviewRenderResult:
        with self._lock:
            self.ab_controller.set_split_ratio(ratio)
            return self.render_preview_sync(is_proxy=interactive_drag)

    def copy_a_to_b(self) -> StudioPreviewRenderResult:
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            self._flush_pending_drag_locked()
            pre_snap = self._capture_edit_snapshot_locked()
            self._edit_revision += 1
            self.ab_controller.copy_a_to_b()
            self._sync_matched_slots_locked()
            post_snap = self._capture_edit_snapshot_locked()
            if self._snapshots_differ(pre_snap, post_snap):
                self._push_undo_operation_locked(
                    _StudioUndoOperation(before=pre_snap, after=post_snap, target_slot="B")
                )
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            return self.render_preview_sync(is_proxy=False)

    def copy_b_to_a(self) -> StudioPreviewRenderResult:
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            self._flush_pending_drag_locked()
            pre_snap = self._capture_edit_snapshot_locked()
            self._edit_revision += 1
            self.ab_controller.copy_b_to_a()
            self._sync_matched_slots_locked()
            post_snap = self._capture_edit_snapshot_locked()
            if self._snapshots_differ(pre_snap, post_snap):
                self._push_undo_operation_locked(
                    _StudioUndoOperation(before=pre_snap, after=post_snap, target_slot="A")
                )
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            return self.render_preview_sync(is_proxy=False)

    def swap_a_and_b(self) -> StudioPreviewRenderResult:
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            self._flush_pending_drag_locked()
            pre_snap = self._capture_edit_snapshot_locked()
            self._edit_revision += 1
            self.ab_controller.swap_a_and_b()
            self._sync_matched_slots_locked()
            post_snap = self._capture_edit_snapshot_locked()
            if self._snapshots_differ(pre_snap, post_snap):
                self._push_undo_operation_locked(
                    _StudioUndoOperation(before=pre_snap, after=post_snap, target_slot=None)
                )
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            return self.render_preview_sync(is_proxy=False)

    def set_annotation_white_nits(self, nits: float) -> StudioPreviewRenderResult:
        with self._lock:
            self._edit_revision += 1
            self.document.annotation_reference_white_nits = clamp_annotation_white_nits(nits)
            self._rebuild_composited_linear_source()
            return self.render_preview_sync(is_proxy=False)

    # ------------------------------------------------------------------
    # Progressive Preview Rendering & Main-Thread Marshaling
    # ------------------------------------------------------------------

    def _create_render_job_locked(self, *, is_proxy: bool) -> StudioPreviewRenderJob:
        self._refresh_monitor_profile_if_stale_locked()
        self._latest_revision += 1
        rev = self._latest_revision
        if self._active_job is not None and not self._active_job.done_event.is_set():
            self._active_job.cancel()
            self._cancelled_jobs_count += 1

        if self._composited_linear_scrgb is not None:
            src = self._composited_linear_scrgb
        elif self.document.sdr_preview_cache is not None:
            sdr_f = self.document.sdr_preview_cache.astype(np.float32) / 255.0
            src = sdr_f * float(self.document.tone_map_params.white_scale)
        else:
            src = np.zeros((32, 32, 3), dtype=np.float32)

        params_a = (
            self.document.capture_default_tone_map_params
            if self._reference_hold_active
            else self.ab_controller.params_a
        )
        params_b = (
            self.document.capture_default_tone_map_params
            if self._reference_hold_active
            else self.ab_controller.params_b
        )

        job = StudioPreviewRenderJob(
            revision=rev,
            scrgb_source=src,
            params_a=params_a,
            params_b=params_b,
            view_mode="single_a" if self._reference_hold_active else self.ab_controller.view_mode,
            split_ratio=self.ab_controller.split_ratio,
            active_slot=self.ab_controller.active_slot,
            is_proxy=is_proxy and self.document.can_export_genuine_hdr,
            show_clipping_overlay=self._show_clipping_overlay,
            scope_roi=self._scope_roi,
            display_peak_nits=self.monitor_profile.effective_peak_nits,
            display_peak_source=self.monitor_profile.peak_luminance_source,
        )
        self._active_job = job
        return job

    def _commit_job_result(
        self,
        job: StudioPreviewRenderJob,
        res: Optional[StudioPreviewRenderResult],
        *,
        on_main_thread: bool = True,
    ) -> bool:
        with self._lock:
            if self._disposed or res is None or job.is_cancelled:
                self._late_callbacks_ignored += 1
                return False
            if res.revision < self._applied_revision or res.revision != self._latest_revision:
                self._late_callbacks_ignored += 1
                return False
            if not self.document.can_export_genuine_hdr:
                res = replace(
                    res,
                    scope_analysis=HdrScopeAnalysis.empty(
                        sdr_white_nits=self.active_parameters.sdr_white_nits,
                        target_peak_nits=self.active_parameters.target_peak_nits,
                        display_peak_nits=self.monitor_profile.effective_peak_nits,
                        display_peak_source=self.monitor_profile.peak_luminance_source,
                    ),
                )
            self._applied_revision = res.revision
            self._last_render_result = res
            if not res.is_proxy:
                active_rgb = (
                    res.rgb_b_u8
                    if (self.ab_controller.active_slot == "B" and res.rgb_b_u8 is not None)
                    else res.rgb_a_u8
                )
                self.document.set_sdr_preview_cache(active_rgb)

            if self._has_qt_gui and on_main_thread:
                self._main_thread_gui_updates += 1
                self._last_gui_update_thread_ident = threading.get_ident()
                self._sync_widgets_from_state()
            return True

    def _on_worker_render_ready_main_thread(self, job_obj: object, res_obj: object) -> None:
        if isinstance(job_obj, StudioPreviewRenderJob):
            self._commit_job_result(
                job_obj,
                res_obj if isinstance(res_obj, StudioPreviewRenderResult) else None,
                on_main_thread=True,
            )

    def render_preview_sync(self, *, is_proxy: bool = False) -> StudioPreviewRenderResult:
        with self._lock:
            job = self._create_render_job_locked(is_proxy=is_proxy)
        res = job.execute()
        assert res is not None
        self._commit_job_result(job, res, on_main_thread=True)
        assert self._last_render_result is not None
        return self._last_render_result

    def schedule_preview_render_async(
        self,
        *,
        is_proxy: bool = False,
        artificial_delay_sec: float = 0.0,
    ) -> StudioPreviewRenderJob:
        """
        Launches a background worker thread to execute `StudioPreviewRenderJob`.
        When Qt GUI is active, marshals the finished result onto the main GUI thread via
        `_signal_relay.render_ready` (`QueuedConnection`) so background threads never touch
        Qt widgets or `QPixmap`.
        """
        with self._lock:
            job = self._create_render_job_locked(is_proxy=is_proxy)
            weak_self = weakref.ref(self)
            has_qt = self._has_qt_gui

        def _worker() -> None:
            if artificial_delay_sec > 0.0:
                time.sleep(artificial_delay_sec)
            if job.is_cancelled:
                return
            try:
                res = job.execute()
            except Exception:
                return
            studio_ref = weak_self()
            if studio_ref is not None and not studio_ref.is_disposed:
                if has_qt and hasattr(studio_ref, "_signal_relay"):
                    # Commit pure NumPy result and marshal widget/QPixmap update onto main Qt thread
                    studio_ref._commit_job_result(job, res, on_main_thread=False)
                    try:
                        studio_ref._signal_relay.render_ready.emit(job, res)
                    except RuntimeError:
                        pass
                else:
                    studio_ref._commit_job_result(job, res, on_main_thread=False)

        t = threading.Thread(
            target=_worker,
            name=f"PrismwakeHdrStudioPreviewRev{job.revision}",
            daemon=True,
        )
        t.start()
        return job

    # ------------------------------------------------------------------
    # Export & Overlay Application Actions (Off-GUI-Thread Worker + Snapshots)
    # ------------------------------------------------------------------

    def _validate_studio_export_request(
        self,
        export_format: str,
        *,
        jxr_backend: Optional[Any] = None,
        allow_mock_test_backend: bool = False,
    ) -> str:
        norm_fmt = normalize_export_format(export_format)
        if norm_fmt in HDR_CAPABLE_EXPORT_FORMATS and not self.document.can_export_genuine_hdr:
            raise SdrSourceCannotExportHdrError(SDR_ONLY_HDR_DISABLED_REASON)
        if norm_fmt in ("hdr_jxr", "dual_png_jxr"):
            eff_jxr_b = jxr_backend or get_active_jxr_backend()
            if getattr(eff_jxr_b, "is_mock_test_backend", False) and not allow_mock_test_backend:
                raise JxrCodecUnavailableError(
                    "Refusing to export .jxr with mock test backend unless allow_mock_test_backend=True. "
                    + JXR_UNAVAILABLE_ACTIONABLE_MESSAGE
                )
            if not eff_jxr_b.is_available():
                raise JxrCodecUnavailableError(JXR_UNAVAILABLE_ACTIONABLE_MESSAGE)
        return norm_fmt

    def _prompt_studio_export_overwrite_conflict(
        self,
        report: ExportPathConflictReport,
        *,
        conflict_resolution: Optional[str] = None,
    ) -> Tuple[str, Sequence[Path | str]]:
        if conflict_resolution is not None:
            norm_res = str(conflict_resolution).strip().lower()
            if norm_res in ("overwrite", "overwrite_approved", "replace"):
                return ("overwrite_approved", report.existing_paths)
            if norm_res in ("auto_rename", "rename", "keep_both", "keep_existing"):
                return ("auto_rename", ())
            return ("cancel", ())

        if self._export_conflict_callback is not None:
            return self._export_conflict_callback(report)

        if not self._has_qt_gui:
            return ("cancel", ())

        affected_str = "\n".join(f"• {p.name}" for p in report.existing_paths)
        msg_box = QMessageBox(self)
        msg_box.setWindowTitle("Prismwake HDR Studio — Confirm File Overwrite")
        msg_box.setIcon(QMessageBox.Icon.Warning)
        msg_box.setText(
            f"The following target export file(s) already exist in {report.target_dir}:\n\n"
            f"{affected_str}\n\n"
            f"Choose how to proceed:"
        )
        rename_btn = msg_box.addButton(
            f"Save as {report.suggested_stem} (Keep Existing)",
            QMessageBox.ButtonRole.AcceptRole,
        )
        overwrite_btn = msg_box.addButton(
            f"Overwrite {len(report.existing_paths)} Listed File(s)",
            QMessageBox.ButtonRole.DestructiveRole,
        )
        cancel_btn = msg_box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        msg_box.setDefaultButton(rename_btn)
        msg_box.setEscapeButton(cancel_btn)
        msg_box.exec()
        clicked = msg_box.clickedButton()
        if clicked == rename_btn:
            return ("auto_rename", ())
        if clicked == overwrite_btn:
            return ("overwrite_approved", report.existing_paths)
        return ("cancel", ())

    def create_studio_export_snapshot(
        self,
        export_format: str = "dual_png_exr",
        *,
        save_dir: Optional[Path | str] = None,
        prefix: Optional[str] = None,
        explicit_base_path: Optional[Path | str] = None,
        conflict_policy: str = "fail",
        overwrite_approved_paths: Optional[Sequence[Path | str]] = None,
        overwrite_approved_identities: Optional[Mapping[str, Tuple[str, int]]] = None,
        jxr_backend: Optional[Any] = None,
        allow_mock_test_backend: bool = False,
        simulate_commit_replace_failure: Optional[Callable[[Path, Path, int], None]] = None,
        commit_phase_hook: Optional[Callable[[int, Path, Path], None]] = None,
        artificial_io_delay_sec: float = 0.0,
        worker_started_event: Optional[threading.Event] = None,
        worker_proceed_event: Optional[threading.Event] = None,
    ) -> StudioExportJobSnapshot:
        """
        Captures an isolated, immutable `StudioExportJobSnapshot` in O(1) time under `self._lock`:
          - Clones `self.document` (`clone_for_export_snapshot`) with an independent
            `HdrSourceBuffer` handle and a deep-copied `annotations_snapshot` + `active_params`.
          - Defers heavy linear-scRGB annotation compositing (`prepare_export_scrgb_pixels`)
            and SDR tone-mapping (`tone_map_scrgb_to_srgb`) entirely onto the background worker
            thread (`execute_on_worker`) so 1080p/4K exports never block the Qt GUI thread.
          - Precedence of output location:
              1. `explicit_base_path` (when provided) specifies the exact directory and stem.
              2. `save_dir` and `prefix` (when provided) override `self.save_dir` and
                 `self.screenshot_prefix` for this job without mutating Studio defaults.
        """
        t_snap0 = time.perf_counter()
        norm_fmt = self._validate_studio_export_request(
            export_format,
            jxr_backend=jxr_backend,
            allow_mock_test_backend=allow_mock_test_backend,
        )
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            active_p = self._resolve_params_for_current_profile(self.ab_controller.active_params)
            self.document.update_tone_map_parameters(active_p, regenerate_preview=False)
            has_hdr = self.document.can_export_genuine_hdr
            if not has_hdr and self.document.sdr_preview_cache is None:
                raise RuntimeError("No image data available to export from HDR Studio.")

            frozen_doc = self.document.clone_for_export_snapshot(
                active_params=active_p,
                annotation_white_nits=self.document.annotation_reference_white_nits,
                clone_sdr_cache=not has_hdr,
                copy_hdr_pixels=False,
            )
            sdr_copy: Optional[np.ndarray] = (
                frozen_doc.sdr_preview_cache if not has_hdr else None
            )

            eff_save_dir = (
                Path(save_dir).expanduser()
                if save_dir is not None
                else Path(self.save_dir)
            )
            eff_prefix = (
                str(prefix).strip()
                if (prefix is not None and str(prefix).strip())
                else str(self.screenshot_prefix or "Prismwake")
            )
            durable_cbs = tuple(self._durable_export_callbacks)
            edit_rev = int(self._edit_revision)
            snap_ms = (time.perf_counter() - t_snap0) * 1000.0
            weak_self = weakref.ref(self)

            def _cleanup_worker_state(done_snap: StudioExportJobSnapshot) -> None:
                st = weak_self()
                if st is None:
                    return
                with st._lock:
                    st._export_in_progress = False
                    if st._active_export_snapshot is done_snap:
                        st._active_export_snapshot = None
                    st._last_export_snapshot = done_snap
                    st.last_export_worker_thread_ident = done_snap.worker_thread_ident
                    r = done_snap.result
                    st._last_export_result = r
                    if r is not None and r.ok and r.primary_path is not None:
                        st._last_export_dir = r.primary_path.parent

            return StudioExportJobSnapshot(
                job_id=_next_studio_export_job_id(),
                export_format=norm_fmt,
                save_dir=eff_save_dir,
                prefix=eff_prefix,
                active_params=active_p,
                composited_scrgb=None,
                sdr_rgb_array=sdr_copy,
                hdr_doc=frozen_doc,
                explicit_base_path=Path(explicit_base_path).expanduser() if explicit_base_path is not None else None,
                conflict_policy=str(conflict_policy or "fail"),
                overwrite_approved_paths=tuple(Path(p) for p in (overwrite_approved_paths or ())),
                overwrite_approved_identities=(
                    dict(overwrite_approved_identities)
                    if overwrite_approved_identities is not None
                    else None
                ),
                jxr_backend=jxr_backend,
                allow_mock_test_backend=bool(allow_mock_test_backend),
                simulate_commit_replace_failure=simulate_commit_replace_failure,
                commit_phase_hook=commit_phase_hook,
                artificial_io_delay_sec=max(0.0, float(artificial_io_delay_sec)),
                worker_started_event=worker_started_event,
                worker_proceed_event=worker_proceed_event,
                origin_document=self.document,
                durable_callbacks=durable_cbs,
                on_worker_state_cleanup=_cleanup_worker_state,
                studio_edit_revision=edit_rev,
                snapshot_created_elapsed_ms=snap_ms,
            )

    def start_studio_export_async(
        self,
        export_format: str = "dual_png_exr",
        *,
        save_dir: Optional[Path | str] = None,
        prefix: Optional[str] = None,
        explicit_base_path: Optional[Path | str] = None,
        conflict_policy: str = "fail",
        overwrite_approved_paths: Optional[Sequence[Path | str]] = None,
        overwrite_approved_identities: Optional[Mapping[str, Tuple[str, int]]] = None,
        jxr_backend: Optional[Any] = None,
        allow_mock_test_backend: bool = False,
        simulate_commit_replace_failure: Optional[Callable[[Path, Path, int], None]] = None,
        commit_phase_hook: Optional[Callable[[int, Path, Path], None]] = None,
        artificial_io_delay_sec: float = 0.0,
        worker_started_event: Optional[threading.Event] = None,
        worker_proceed_event: Optional[threading.Event] = None,
    ) -> Optional[StudioExportJobSnapshot]:
        """
        Starts a bounded background export worker off the Qt GUI thread and returns the
        `StudioExportJobSnapshot` immediately without blocking UI input or timers.
        Rejects duplicate rapid triggers while an export is already in progress.
        """
        with self._lock:
            if self._disposed:
                return None
            if self._export_in_progress:
                self._rejected_concurrent_exports += 1
                return None
            eff_delay = (
                float(artificial_io_delay_sec)
                if float(artificial_io_delay_sec) > 0.0
                else float(getattr(self, "_artificial_export_delay_sec", 0.0) or 0.0)
            )
            snapshot = self.create_studio_export_snapshot(
                export_format,
                save_dir=save_dir,
                prefix=prefix,
                explicit_base_path=explicit_base_path,
                conflict_policy=conflict_policy,
                overwrite_approved_paths=overwrite_approved_paths,
                overwrite_approved_identities=overwrite_approved_identities,
                jxr_backend=jxr_backend,
                allow_mock_test_backend=allow_mock_test_backend,
                simulate_commit_replace_failure=simulate_commit_replace_failure,
                commit_phase_hook=commit_phase_hook,
                artificial_io_delay_sec=eff_delay,
                worker_started_event=worker_started_event,
                worker_proceed_event=worker_proceed_event,
            )
            self._export_in_progress = True
            self._active_export_snapshot = snapshot
            weak_self = weakref.ref(self)
            has_qt = self._has_qt_gui

        with _ACTIVE_STUDIO_EXPORTS_LOCK:
            _ACTIVE_STUDIO_EXPORT_SNAPSHOTS.add(snapshot)

        if self._has_qt_gui:
            if hasattr(self, "quick_export_btn"):
                self.quick_export_btn.setEnabled(False)
                self.quick_export_btn.setText("Exporting...")
            if hasattr(self, "export_btn"):
                self.export_btn.setEnabled(False)
            if hasattr(self, "export_status_label"):
                self.export_status_label.setText("Exporting in background...")

        def _export_worker() -> None:
            try:
                snapshot.execute_on_worker()
                studio_ref = weak_self()
                if studio_ref is not None and has_qt and hasattr(studio_ref, "_signal_relay"):
                    try:
                        studio_ref._signal_relay.export_ready.emit(snapshot)
                    except RuntimeError:
                        pass
            finally:
                with _ACTIVE_STUDIO_EXPORTS_LOCK:
                    _ACTIVE_STUDIO_EXPORT_SNAPSHOTS.discard(snapshot)

        t = threading.Thread(
            target=_export_worker,
            name=f"PrismwakeStudioExportJob{snapshot.job_id}",
            daemon=True,
        )
        t.start()
        return snapshot

    def discover_pending_export_recoveries(
        self,
        directory: Optional[Path | str] = None,
    ) -> List[Path]:
        """
        Scans `directory` (or `self.save_dir` and `self._last_export_dir`) for pending
        `.prismwake_export_recovery_*.json` records using
        `hdrstudio.export_pipeline.find_pending_export_rollback_records` and updates the
        Studio recovery UI controls.

        Records in `state == "committed"` are automatically cleaned up (auxiliary files only;
        saved outputs are never modified) and are NEVER offered as rollback/undo operations.
        Actively executing export transactions are skipped.
        """
        from .export_pipeline import (
            find_pending_export_rollback_records,
            inspect_export_recovery_record,
            retry_export_rollback_recovery,
        )

        dirs_to_scan: List[Path] = []
        if directory is not None:
            dirs_to_scan.append(Path(directory).expanduser())
        else:
            s_dir = getattr(self, "save_dir", None)
            if s_dir is not None:
                dirs_to_scan.append(Path(s_dir))
            l_dir = getattr(self, "_last_export_dir", None)
            if l_dir is not None and (s_dir is None or Path(l_dir) != Path(s_dir)):
                dirs_to_scan.append(Path(l_dir))

        discovered_rollback: List[Path] = []
        discovered_cleanup: List[Path] = []
        discovered_legacy: List[Path] = []
        seen: set[str] = set()
        for d in dirs_to_scan:
            for rec in find_pending_export_rollback_records(d):
                k = str(rec)
                if k in seen:
                    continue
                seen.add(k)
                info = inspect_export_recovery_record(rec)
                if info.get("is_active"):
                    continue
                if info.get("is_ambiguous_legacy"):
                    # Never auto-delete or auto-rollback ambiguous legacy records
                    discovered_legacy.append(rec)
                    continue
                if info.get("is_committed_cleanup"):
                    # Safe post-commit auxiliary cleanup (and sync retry) only; never undo saved outputs
                    cleanup_out = retry_export_rollback_recovery(rec, preserve_user_edits=True)
                    if not cleanup_out.get("ok") and rec.exists():
                        discovered_cleanup.append(rec)
                    continue
                discovered_rollback.append(rec)

        self._pending_export_recovery_records = discovered_rollback
        self._pending_export_cleanup_records = discovered_cleanup
        self._pending_ambiguous_legacy_records = discovered_legacy
        if discovered_rollback:
            if (
                self._last_rollback_recovery_record_path is None
                or not self._last_rollback_recovery_record_path.exists()
            ):
                self._last_rollback_recovery_record_path = discovered_rollback[0]
        else:
            self._last_rollback_recovery_record_path = None
        self._sync_export_recovery_ui()
        return list(discovered_rollback)

    def _sync_export_recovery_ui(self, status_override: str = "") -> None:
        """Synchronizes `btn_retry_export_recovery` visibility and recovery/cleanup status text."""
        pending_recs = getattr(self, "_pending_export_recovery_records", [])
        pending_cleanup = getattr(self, "_pending_export_cleanup_records", [])
        pending_legacy = getattr(self, "_pending_ambiguous_legacy_records", [])
        pending_count = len(pending_recs)
        cleanup_count = len(pending_cleanup)
        legacy_count = len(pending_legacy)
        last_rec = getattr(self, "_last_rollback_recovery_record_path", None)
        if pending_count == 0 and last_rec is not None:
            if last_rec.exists():
                pending_count = 1
        if status_override:
            self.last_export_status_text = status_override
        elif pending_count > 0:
            self.last_export_status_text = (
                f"Pending export recovery ({pending_count} record"
                f"{'s' if pending_count != 1 else ''}) — click 'Retry Export Recovery'."
            )
        elif legacy_count > 0:
            self.last_export_status_text = (
                f"Ambiguous legacy export record ({legacy_count} record"
                f"{'s' if legacy_count != 1 else ''}; live files & backups preserved) — inspect before cleanup or restore."
            )
        elif cleanup_count > 0:
            self.last_export_status_text = (
                f"Pending export cleanup ({cleanup_count} record"
                f"{'s' if cleanup_count != 1 else ''}; saved files are intact) — click 'Retry Export Cleanup'."
            )
        if getattr(self, "_has_qt_gui", False) and not getattr(self, "_disposed", False):
            try:
                if hasattr(self, "btn_retry_export_recovery"):
                    total_actionable = pending_count + cleanup_count + legacy_count
                    self.btn_retry_export_recovery.setVisible(total_actionable > 0)
                    if pending_count > 0:
                        self.btn_retry_export_recovery.setText(
                            f"Retry Export Recovery ({pending_count})"
                        )
                    elif legacy_count > 0:
                        self.btn_retry_export_recovery.setText(
                            f"Inspect Legacy Export ({legacy_count})"
                        )
                    elif cleanup_count > 0:
                        self.btn_retry_export_recovery.setText(
                            f"Retry Export Cleanup ({cleanup_count})"
                        )
                if hasattr(self, "export_status_label") and self.last_export_status_text:
                    self.export_status_label.setText(self.last_export_status_text)
            except RuntimeError:
                pass

    def _on_retry_export_recovery_clicked(self) -> Dict[str, Any]:
        """UI slot connected to `btn_retry_export_recovery.clicked`."""
        return self.retry_last_export_rollback_recovery(preserve_user_edits=True)

    def retry_last_export_rollback_recovery(
        self,
        record_path: Optional[Path | str] = None,
        *,
        preserve_user_edits: bool = True,
        legacy_resolution: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Retries rollback recovery (or post-commit auxiliary cleanup) for the most recent
        pending record (or explicit `record_path`) using
        `hdrstudio.export_pipeline.retry_export_rollback_recovery`.
        """
        from .export_pipeline import retry_export_rollback_recovery

        if record_path is not None:
            target: Optional[Path] = Path(record_path)
        else:
            target = self._last_rollback_recovery_record_path
            if target is None or not target.exists():
                cleanup_recs = [
                    p for p in getattr(self, "_pending_export_cleanup_records", []) if p.exists()
                ]
                legacy_recs = [
                    p for p in getattr(self, "_pending_ambiguous_legacy_records", []) if p.exists()
                ]
                if cleanup_recs:
                    target = cleanup_recs[0]
                elif legacy_recs:
                    target = legacy_recs[0]
                else:
                    discovered = self.discover_pending_export_recoveries()
                    if discovered:
                        target = discovered[0]
                    else:
                        cleanup_recs2 = getattr(self, "_pending_export_cleanup_records", [])
                        legacy_recs2 = getattr(self, "_pending_ambiguous_legacy_records", [])
                        if cleanup_recs2:
                            target = cleanup_recs2[0]
                        elif legacy_recs2:
                            target = legacy_recs2[0]

        if target is None:
            self._sync_export_recovery_ui()
            return {
                "ok": True,
                "already_recovered": True,
                "mode": "already_recovered",
                "restored_destinations": [],
                "removed_new_outputs": [],
                "skipped_user_modified_destinations": [],
                "remaining_failed_destinations": [],
                "retained_backups": {},
                "record_path": None,
            }
        outcome = retry_export_rollback_recovery(target, preserve_user_edits=preserve_user_edits, legacy_resolution=legacy_resolution)
        is_cleanup = outcome.get("mode") == "post_commit_cleanup"
        if outcome.get("ok"):
            if self._last_rollback_recovery_record_path == target:
                self._last_rollback_recovery_record_path = None
            remaining = self.discover_pending_export_recoveries(directory=target.parent)
            if not remaining and not getattr(self, "_pending_export_cleanup_records", []):
                self._sync_export_recovery_ui(
                    status_override=(
                        "Export cleanup completed (saved files intact)."
                        if is_cleanup
                        else "Export recovery completed."
                    )
                )
        else:
            if outcome.get("active_export_in_progress"):
                self._sync_export_recovery_ui(
                    status_override="Export is currently in progress; recovery deferred."
                )
            elif outcome.get("ambiguous_legacy_record"):
                self._sync_export_recovery_ui(
                    status_override=(
                        "Ambiguous legacy export record: live files and backups preserved; "
                        "choose explicit cleanup or restore."
                    )
                )
            elif is_cleanup:
                self._sync_export_recovery_ui(
                    status_override="Export cleanup incomplete (saved files are intact) — retry after closing locked temporary files."
                )
            else:
                skipped = list(outcome.get("skipped_user_modified_destinations") or [])
                if skipped:
                    names = ", ".join(Path(s).name for s in skipped)
                    self._sync_export_recovery_ui(
                        status_override=(
                            f"Recovery conflict: preserved user-modified file(s): {names}."
                        )
                    )
                else:
                    self._sync_export_recovery_ui(
                        status_override="Export recovery incomplete — retry again after closing locked files."
                    )
        return outcome

    def cancel_active_export(self, *, wait_ms: int = 1500) -> bool:
        with self._lock:
            snap = self._active_export_snapshot
        if snap is None:
            return False
        if snap.files_committed or (snap.result is not None and snap.result.ok):
            return False
        snap.cancel_event.set()
        if snap.worker_proceed_event is not None:
            snap.worker_proceed_event.set()
        if wait_ms > 0:
            snap.done_event.wait(timeout=max(0.01, float(wait_ms) / 1000.0))
        if snap.files_committed or (snap.result is not None and snap.result.ok):
            snap.late_cancel_after_commit = True
            if snap.result is not None:
                snap.result.late_cancel_ignored = True
            return False
        return True

    def retry_failed_export_history(
        self,
        snapshot: Optional[StudioExportJobSnapshot] = None,
    ) -> bool:
        """
        Retries durable History callbacks for a committed export snapshot whose initial
        History persistence encountered a transient database or I/O error, without
        re-encoding or overwriting the saved PNG/EXR/JXR files.
        """
        snap = snapshot or self._last_export_snapshot
        if snap is None:
            return False
        ok = snap.run_durable_callbacks_once()
        if ok:
            res = snap.result
            if res is not None and res.ok:
                names = ", ".join(p.name for p in res.saved_paths)
                self.last_export_status_text = f"Saved: {names}"
                if self._has_qt_gui and not self._disposed and hasattr(self, "export_status_label"):
                    try:
                        self.export_status_label.setText(self.last_export_status_text)
                    except RuntimeError:
                        pass
        return ok

    def _on_worker_export_ready_main_thread(self, snapshot_obj: object) -> None:
        if isinstance(snapshot_obj, StudioExportJobSnapshot):
            self._finalize_studio_export_snapshot(snapshot_obj, _initial_completion=True)

    def _finalize_studio_export_snapshot(
        self,
        snapshot: StudioExportJobSnapshot,
        *,
        _initial_completion: bool = False,
    ) -> Optional[DualExportResult]:
        with self._lock:
            snapshot.finalized_on_gui = True
            self._export_in_progress = False
            if self._active_export_snapshot is snapshot:
                self._active_export_snapshot = None
            self._last_export_snapshot = snapshot
            self.last_export_worker_thread_ident = snapshot.worker_thread_ident
            res = snapshot.result
            self._last_export_result = res
            if res is not None and res.rollback_recovery_record_path is not None:
                rec_p = Path(res.rollback_recovery_record_path)
                self._last_rollback_recovery_record_path = rec_p
                if rec_p not in self._pending_export_recovery_records:
                    self._pending_export_recovery_records.insert(0, rec_p)
            if res is not None and getattr(res, "pending_cleanup_record_path", None) is not None:
                clean_p = Path(res.pending_cleanup_record_path)
                if clean_p not in self._pending_export_cleanup_records:
                    self._pending_export_cleanup_records.insert(0, clean_p)
            if res is not None and res.ok:
                if res.primary_path is not None:
                    self._last_export_dir = res.primary_path.parent
                existing_paths = {v.file_path for v in self.document.export_variants}
                for v_rec in res.variants:
                    if v_rec.file_path not in existing_paths:
                        self.document.record_export_variant(v_rec)

        if not snapshot.durable_callbacks_executed and (
            not _initial_completion or snapshot.durable_callbacks_attempts == 0
        ):
            snapshot.run_durable_callbacks_once()

        if res is not None and res.ok and not snapshot.durable_callbacks_executed and res.history_persistence_error:
            warn_msg = (
                f"Files saved ({', '.join(p.name for p in res.saved_paths)}), "
                f"but History couldn't be updated: {res.history_persistence_error}"
            )
            if warn_msg not in self.history_warnings:
                self.history_warnings.append(warn_msg)

        status_txt = ""
        if res is not None and res.ok:
            names = ", ".join(p.name for p in res.saved_paths)
            if not snapshot.durable_callbacks_executed and res.history_persistence_error:
                status_txt = f"Saved: {names} (Warning: Files saved, but History couldn't be updated)"
            elif snapshot.late_cancel_after_commit or getattr(res, "late_cancel_ignored", False):
                status_txt = f"Saved: {names} (Cancel arrived after file commit)"
            else:
                status_txt = f"Saved: {names}"
        elif snapshot.error is not None:
            status_txt = f"Export failed: {snapshot.error}"
        elif res is not None and res.error_message:
            status_txt = res.error_message
        self.last_export_status_text = status_txt

        if self._has_qt_gui and not self._disposed:
            try:
                if hasattr(self, "quick_export_btn"):
                    self.quick_export_btn.setEnabled(True)
                    self.quick_export_btn.setText("Quick Export")
                if hasattr(self, "export_btn"):
                    self.export_btn.setEnabled(True)
                if hasattr(self, "export_status_label") and status_txt:
                    self.export_status_label.setText(status_txt)
                if res is not None and (
                    res.rollback_recovery_record_path is not None
                    or getattr(res, "pending_cleanup_record_path", None) is not None
                ):
                    self._sync_export_recovery_ui(status_override=status_txt)
            except RuntimeError:
                pass

        on_gui_thread = threading.get_ident() == self._gui_thread_ident
        if res is not None and res.ok and not res.cancelled and not snapshot._gui_signal_emitted:
            if not self._has_qt_gui or (on_gui_thread and not self._disposed):
                snapshot._gui_signal_emitted = True
                try:
                    self.export_completed.emit(res)
                except RuntimeError:
                    pass
        return res

    def _wait_and_finalize_studio_export(
        self,
        snapshot: Optional[StudioExportJobSnapshot] = None,
        *,
        timeout: float = 15.0,
    ) -> DualExportResult:
        if snapshot is None:
            with self._lock:
                snapshot = self._active_export_snapshot or self._last_export_snapshot
        if snapshot is None:
            raise RuntimeError("No active or completed Studio export snapshot to finalize.")
        t_deadline = time.perf_counter() + max(0.1, float(timeout))
        while not snapshot.done_event.wait(timeout=0.002):
            if HAS_QT:
                app = QApplication.instance()
                if app is not None:
                    try:
                        app.processEvents()
                    except Exception:
                        pass
            if time.perf_counter() > t_deadline:
                break
        if HAS_QT:
            app = QApplication.instance()
            if app is not None:
                try:
                    app.processEvents()
                except Exception:
                    pass
        self._finalize_studio_export_snapshot(snapshot, _initial_completion=True)
        if snapshot.error is not None:
            raise snapshot.error
        assert snapshot.result is not None
        return snapshot.result

    def quick_export_from_studio(
        self,
        export_format: str = "dual_png_exr",
        *,
        save_dir: Optional[Path | str] = None,
        prefix: Optional[str] = None,
        async_mode: bool = False,
        artificial_io_delay_sec: float = 0.0,
    ) -> Optional[DualExportResult]:
        snap = self.start_studio_export_async(
            export_format,
            save_dir=save_dir,
            prefix=prefix,
            artificial_io_delay_sec=artificial_io_delay_sec,
        )
        if snap is None or async_mode:
            return None
        return self._wait_and_finalize_studio_export(snap)

    def export_as_from_studio(
        self,
        chosen_file_path: Path | str,
        *,
        export_format: str = "dual_png_exr",
        conflict_resolution: Optional[str] = None,
        async_mode: bool = False,
        artificial_io_delay_sec: float = 0.0,
    ) -> Optional[DualExportResult]:
        norm_fmt = self._validate_studio_export_request(export_format)
        chosen_path = Path(chosen_file_path).expanduser()
        report = inspect_export_path_conflicts(chosen_path, norm_fmt)
        eff_policy = "fail"
        eff_approved: Sequence[Path | str] = ()
        eff_approved_identities: Optional[Dict[str, Tuple[str, int]]] = None
        if report.has_conflicts:
            decision, approved_list = self._prompt_studio_export_overwrite_conflict(
                report, conflict_resolution=conflict_resolution
            )
            if decision == "cancel":
                return DualExportResult(
                    ok=False,
                    export_format=norm_fmt,
                    capture_id=self.document.capture_id,
                    shared_basename=report.requested_stem,
                    cancelled=True,
                    error_message="Export cancelled by user at overwrite confirmation.",
                )
            eff_policy = decision
            eff_approved = approved_list
            if eff_policy == "overwrite_approved":
                from .export_pipeline import _normalize_path_key
                _approved_keys = {_normalize_path_key(ap) for ap in eff_approved}
                eff_approved_identities = {
                    k: v
                    for k, v in (report.existing_file_identities or {}).items()
                    if _normalize_path_key(k) in _approved_keys
                }

        snap = self.start_studio_export_async(
            norm_fmt,
            explicit_base_path=chosen_path,
            conflict_policy=eff_policy,
            overwrite_approved_paths=eff_approved,
            overwrite_approved_identities=eff_approved_identities,
            artificial_io_delay_sec=artificial_io_delay_sec,
        )
        if snap is None or async_mode:
            return None
        return self._wait_and_finalize_studio_export(snap)

    def export_from_studio(
        self,
        export_format: str = "dual_png_exr",
        *,
        save_dir: Optional[Path | str] = None,
        prefix: Optional[str] = None,
        explicit_base_path: Optional[Path | str] = None,
        conflict_policy: str = "fail",
        overwrite_approved_paths: Optional[Sequence[Path | str]] = None,
        jxr_backend: Optional[Any] = None,
        allow_mock_test_backend: bool = False,
        simulate_commit_replace_failure: Optional[Callable[[Path, Path, int], None]] = None,
        commit_phase_hook: Optional[Callable[[int, Path, Path], None]] = None,
        artificial_io_delay_sec: float = 0.0,
        worker_started_event: Optional[threading.Event] = None,
        worker_proceed_event: Optional[threading.Event] = None,
    ) -> DualExportResult:
        snap = self.start_studio_export_snapshot_job(
            export_format,
            save_dir=save_dir,
            prefix=prefix,
            explicit_base_path=explicit_base_path,
            conflict_policy=conflict_policy,
            overwrite_approved_paths=overwrite_approved_paths,
            jxr_backend=jxr_backend,
            allow_mock_test_backend=allow_mock_test_backend,
            simulate_commit_replace_failure=simulate_commit_replace_failure,
            commit_phase_hook=commit_phase_hook,
            artificial_io_delay_sec=artificial_io_delay_sec,
            worker_started_event=worker_started_event,
            worker_proceed_event=worker_proceed_event,
        )
        return self._wait_and_finalize_studio_export(snap)

    def start_studio_export_snapshot_job(
        self,
        export_format: str = "dual_png_exr",
        *,
        save_dir: Optional[Path | str] = None,
        prefix: Optional[str] = None,
        explicit_base_path: Optional[Path | str] = None,
        conflict_policy: str = "fail",
        overwrite_approved_paths: Optional[Sequence[Path | str]] = None,
        jxr_backend: Optional[Any] = None,
        allow_mock_test_backend: bool = False,
        simulate_commit_replace_failure: Optional[Callable[[Path, Path, int], None]] = None,
        commit_phase_hook: Optional[Callable[[int, Path, Path], None]] = None,
        artificial_io_delay_sec: float = 0.0,
        worker_started_event: Optional[threading.Event] = None,
        worker_proceed_event: Optional[threading.Event] = None,
    ) -> StudioExportJobSnapshot:
        snap = self.start_studio_export_async(
            export_format,
            save_dir=save_dir,
            prefix=prefix,
            explicit_base_path=explicit_base_path,
            conflict_policy=conflict_policy,
            overwrite_approved_paths=overwrite_approved_paths,
            jxr_backend=jxr_backend,
            allow_mock_test_backend=allow_mock_test_backend,
            simulate_commit_replace_failure=simulate_commit_replace_failure,
            commit_phase_hook=commit_phase_hook,
            artificial_io_delay_sec=artificial_io_delay_sec,
            worker_started_event=worker_started_event,
            worker_proceed_event=worker_proceed_event,
        )
        if snap is None:
            raise RuntimeError("HDR Studio export is already in progress or window is disposed.")
        return snap

    def apply_to_capture(self) -> Tuple[ToneMapParameters, np.ndarray]:
        return self.apply_to_capture_overlay()

    def apply_to_capture_overlay(self) -> Tuple[ToneMapParameters, np.ndarray]:
        """
        Intentionally commits the active Slot's `ToneMapParameters` and full-resolution
        tone-mapped SDR image back to `self.document` and notifies the parent `SnipOverlayWindow`.
        """
        with self._lock:
            self._refresh_monitor_profile_if_stale_locked()
            active_p = self._resolve_params_for_current_profile(self.ab_controller.active_params)
            self._committed_params = active_p
            self._committed_ab_snapshot = self._capture_edit_snapshot_locked()
            self._committed_view_mode = str(self.ab_controller.view_mode)
            self._committed_annotation_white_nits = float(self.document.annotation_reference_white_nits)
            self._applied_to_overlay = True
            self.document.update_tone_map_parameters(active_p, regenerate_preview=False)
            if self._composited_linear_scrgb is not None:
                clean_sdr = tone_map_scrgb_to_srgb(self._composited_linear_scrgb, params=active_p)
            elif self.document.sdr_preview_cache is not None:
                clean_sdr = self.document.sdr_preview_cache.copy()
            else:
                clean_sdr = np.zeros((16, 16, 3), dtype=np.uint8)
            self.document.set_sdr_preview_cache(clean_sdr)
            if self._on_apply_to_overlay is not None:
                self._on_apply_to_overlay(active_p, clean_sdr)
            self.applied_to_capture.emit(active_p, clean_sdr)
            return active_p, clean_sdr

    def _dispose_workers_locked(self, *, cancel_export: bool = False) -> None:
        self._disposed = True
        if self._active_job is not None and not self._active_job.done_event.is_set():
            self._active_job.cancel()
            self._cancelled_jobs_count += 1
        if cancel_export and self._active_export_snapshot is not None and not self._active_export_snapshot.done_event.is_set():
            self._active_export_snapshot.cancel_event.set()
            if self._active_export_snapshot.worker_proceed_event is not None:
                self._active_export_snapshot.worker_proceed_event.set()

    def reopen_studio(
        self,
        committed_params: Optional[ToneMapParameters] = None,
        *,
        annotations_snapshot: Optional[Sequence[Dict[str, Any]]] = None,
        annotation_white_nits: Optional[float] = None,
    ) -> None:
        """
        Re-enables and shows the Studio window, synchronizing `_committed_params`, Slot A,
        and `annotations_snapshot` to the latest committed capture state on `SnipOverlayWindow`.
        """
        with self._lock:
            self._disposed = False
            self._cancelled_by_user = False
            self._applied_to_overlay = False
            self._active_params_at_close = None
            self._annotations_at_close = None
            self._ann_white_nits_at_close = None
            self._close_event_depth = 0
            if annotations_snapshot is not None:
                new_ann = HdrCaptureDocument.serialize_annotations_snapshot(annotations_snapshot)
                if new_ann != self.document.annotations_snapshot:
                    self.document.annotations_snapshot = new_ann
                    self.document.set_sdr_preview_cache(None)
            if annotation_white_nits is not None:
                self.document.annotation_reference_white_nits = clamp_annotation_white_nits(annotation_white_nits)
            self.monitor_profile = self.monitor_manager.resolve_profile_for_capture(self.document)
            self._monitor_manager_revision = int(getattr(self.monitor_manager, "revision", 0))
            self._drag_undo_snapshot = None
            self._drag_target_slot = None
            self._undo_stack.clear()
            self._redo_stack.clear()
            latest_committed = (committed_params or self.document.tone_map_params).clamped()
            self._committed_params = latest_committed
            self._committed_annotation_white_nits = float(self.document.annotation_reference_white_nits)
            resolved_reopen = self._resolve_params_for_current_profile(latest_committed)
            snap = self._committed_ab_snapshot
            resolved_a = self._resolve_params_for_current_profile(snap.params_a)
            resolved_b = self._resolve_params_for_current_profile(snap.params_b)
            reopen_preset_name = (
                "Applied Recipe"
                if latest_committed != self.document.capture_default_tone_map_params
                else "Capture Default"
            )
            if snap.active_slot == "B":
                resolved_b = resolved_reopen
                if snap.link_exposure:
                    resolved_a = resolved_a.with_changes(exposure_ev=resolved_reopen.exposure_ev)
                preset_a_name = snap.preset_a_name
                preset_b_name = reopen_preset_name
            else:
                resolved_a = resolved_reopen
                if snap.link_exposure:
                    resolved_b = resolved_b.with_changes(exposure_ev=resolved_reopen.exposure_ev)
                preset_a_name = reopen_preset_name
                preset_b_name = snap.preset_b_name
            self.ab_controller.restore_state(
                params_a=resolved_a,
                preset_a_name=preset_a_name,
                params_b=resolved_b,
                preset_b_name=preset_b_name,
                link_exposure=snap.link_exposure,
                active_slot=snap.active_slot,
                view_mode=self._committed_view_mode,
            )
            self._committed_ab_snapshot = self._capture_edit_snapshot_locked()
            self._sync_matched_slots_locked()
            self.document.update_tone_map_parameters(
                self.ab_controller.active_params, regenerate_preview=False
            )
            self._rebuild_composited_linear_source()
        self._subscribe_to_monitor_manager()
        self.render_preview_sync(is_proxy=False)
        if self._has_qt_gui:
            self._sync_widgets_from_state()
            self.show()
            self.raise_()
            self.activateWindow()

    def close(self) -> bool:  # type: ignore[override]
        with self._lock:
            if not self._disposed:
                self._active_params_at_close = self.ab_controller.active_params.clamped()
                self._annotations_at_close = HdrCaptureDocument.serialize_annotations_snapshot(
                    self.document.annotations_snapshot
                )
                self._ann_white_nits_at_close = float(self.document.annotation_reference_white_nits)
                if not self._applied_to_overlay:
                    self._restore_committed_session_locked()
                self._dispose_workers_locked()
        self._unsubscribe_from_monitor_manager()
        if self._has_qt_gui:
            return bool(super().close())
        return True


HdrStudioDialog = HdrStudioWindow
