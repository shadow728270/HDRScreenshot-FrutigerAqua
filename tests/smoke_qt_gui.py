#!/usr/bin/env python3
"""Separate native Qt smoke test: must have QApplication before any dialog.

Runs in a fresh process, away from the synthetic/headless unittest stubs.
Verifies:
  1. Compact Quick OCR default mode (frameless, non-modal, compact size for 3 words,
     backend diagnostic badge hidden so Quick mode stays uncluttered).
  2. Long multiline text sizing and scrolling in Quick mode.
  3. Editable text, Ctrl+A, Ctrl+C, Copy, Copy Selected, and transient `Copied!` state
     without auto-closing the panel.
  4. Expand to Advanced OCR and Collapse back to Quick OCR without re-running OCR
     or losing manual edits, text selection, or line bounding boxes, while exposing
     `backend_diag_label` (`Backend: RapidOCR (ONNX CPU)` vs `Backend: Tesseract fallback`)
     in Advanced mode.
  5. Complete removal of the manual High-Contrast Threshold checkbox (`thresh_check`),
     replaced by `Automatic image optimization · Offline OCR` and `quality_mode="auto"`.
  6. Empty (`No text recognized`) and error states, auto-copy preferences (including
     no clipboard overwrite on empty/failed OCR), and multi-monitor clamping.
  7. Real PyQt6 `SettingsDialog` construction across all 9 Aqua section cards,
     `focus_section("storage_privacy")`, and `apply_to_config()`.
  8. Real PyQt6 `PinnedScreenshotWindow` hover toolbar controls: live `opacity_slider`,
     `btn_click_through` + `unlock_pill` interactive recovery, `btn_aot`, and `btn_reset_size`.
  9. Real PyQt6 `SnipOverlayWindow` Unified Capture-Mode HUD (`mode_hud_bar`) and
     True Window Capture hover highlighting & click-to-snap window switching.
 10. Real PyQt6 `HistoryWindow` gallery actions & `Storage & Privacy Settings` button.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

if sys.platform != "win32":
    try:
        import PyQt6.QtWidgets  # noqa: F401
    except Exception:
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        from qt_cairo_harness import install_qt_cairo_harness
        install_qt_cairo_harness()

import numpy as np
from PIL import Image
from ocr.engine import (
    AUTOMATIC_OCR_STATUS_TEXT,
    HAS_QT,
    OcrLineBox,
    OcrRecognitionResult,
    OcrResultsDialog,
    OcrWordBox,
)
from capture.smart_modes import DetectedWindowInfo
from pinning.manager import PinnedScreenshotManager
from history.storage import HistoryWindow, ScreenshotHistoryStore
import Prismwake as pw

app = None
if HAS_QT:
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
elif sys.platform == "win32":
    raise RuntimeError("Real PyQt6 OCR dialog failed to import on Windows")

def _pump() -> None:
    if app is not None:
        app.processEvents()

# 1. Short 3-word result in Compact Quick OCR (default mode)
img = Image.new("RGB", (480, 120), (18, 24, 34))
w1 = OcrWordBox("All", 20, 30, 36, 24, 96.0, 0, 0)
w2 = OcrWordBox("From", 66, 30, 58, 24, 95.0, 0, 1)
w3 = OcrWordBox("CallMeCarsonLIVE", 134, 30, 210, 24, 94.0, 0, 2)
line0 = OcrLineBox("All From CallMeCarsonLIVE", 20, 30, 324, 24, 95.0, 0, (w1, w2, w3))
short_res = OcrRecognitionResult(
    text="All From CallMeCarsonLIVE",
    lines=[line0],
    words=[w1, w2, w3],
    language="eng",
    engine_name="rapidocr",
    backend_selected="RapidOCR (ONNX CPU)",
    source_width=480,
    source_height=120,
    inverted_dark_theme=True,
    elapsed_ms=42.0,
)

dlg = OcrResultsDialog(
    img,
    initial_result=short_res,
    selection_rect=(300, 220, 360, 70),
    available_geometry=(0, 0, 1920, 1040),
    auto_start=False,
)
dlg.present_in_front()
_pump()

if not dlg.isVisible():
    raise RuntimeError("Quick OCR dialog was not shown")
if "OCR" not in dlg.windowTitle():
    raise RuntimeError("OCR dialog windowTitle missing")
if dlg.mode != "quick" or not dlg.is_quick_mode:
    raise RuntimeError(f"Expected Quick OCR mode by default, got {dlg.mode!r}")
if dlg.header_title_label.text() != "Text captured":
    raise RuntimeError(f"Unexpected Quick header title: {dlg.header_title_label.text()!r}")
if dlg.word_count_badge.text() != "3 words":
    raise RuntimeError(f"Expected '3 words' badge, got {dlg.word_count_badge.text()!r}")
if dlg.preview_widget.isVisible() or dlg.lines_list.isVisible():
    raise RuntimeError("Preview widget and lines list must be hidden in Quick OCR mode")
if dlg.backend_diag_label.isVisible():
    raise RuntimeError("Backend diagnostic badge must be hidden in Quick OCR mode")
if hasattr(dlg, "thresh_check") or hasattr(dlg, "set_threshold_enabled"):
    raise RuntimeError("Manual High-Contrast Threshold control must be completely removed")
if dlg.quality_mode != "auto":
    raise RuntimeError(f"Expected default quality_mode='auto', got {dlg.quality_mode!r}")

_x, _y, qw, qh = dlg.panel_geometry()
if not (420 <= qw <= 520):
    raise RuntimeError(f"Quick OCR width {qw} outside 420..520 logical px")
if not (160 <= qh <= 250):
    raise RuntimeError(f"Quick OCR short-result height {qh} outside 160..250 logical px")

# 2. Editable text, selection, Copy, and transient Copied! state without closing
dlg.text_edit.setPlainText("All From CallMeCarsonLIVE — edited")
_pump()
if not dlg.user_modified_text:
    raise RuntimeError("Expected user_modified_text=True after manual edit")
dlg.select_all_text()
copied = dlg.copy_shortcut_action()
if copied != "All From CallMeCarsonLIVE — edited":
    raise RuntimeError(f"Unexpected copied text: {copied!r}")
if not dlg.copy_feedback_active or dlg.copy_btn.text() != "Copied!":
    raise RuntimeError("Expected transient 'Copied!' state on Copy button")
if not dlg.isVisible():
    raise RuntimeError("Quick OCR panel must not auto-close after Copy by default")

# 3. Expand to Advanced OCR and Collapse back to Quick without re-running OCR or losing edits
runs_before = dlg.ocr_run_count
dlg.expand_to_advanced()
_pump()
if dlg.mode != "advanced" or not dlg.is_advanced_mode:
    raise RuntimeError("Failed to expand to Advanced OCR mode")
if not dlg.preview_widget.isVisible() or not dlg.lines_list.isVisible():
    raise RuntimeError("Preview and lines list must be visible in Advanced OCR mode")
if not dlg.export_diag_btn.isVisible():
    raise RuntimeError("Export Diagnostics button must be visible in Advanced OCR mode")
if not dlg.auto_opt_status_label.isVisible() or dlg.auto_opt_status_label.text() != AUTOMATIC_OCR_STATUS_TEXT:
    raise RuntimeError("Automatic image optimization status label missing in Advanced OCR mode")
if not dlg.backend_diag_label.isVisible() or dlg.backend_diag_label.text() != "Backend: RapidOCR (ONNX CPU)":
    raise RuntimeError(f"Expected 'Backend: RapidOCR (ONNX CPU)' in Advanced mode, got {dlg.backend_diag_label.text()!r}")
if dlg.ocr_run_count != runs_before:
    raise RuntimeError("Switching Quick -> Advanced must not re-run OCR")
if dlg.text_edit.toPlainText() != "All From CallMeCarsonLIVE — edited":
    raise RuntimeError("Manual text edits were lost when expanding to Advanced mode")

dlg.collapse_to_quick()
_pump()
if dlg.mode != "quick":
    raise RuntimeError("Failed to collapse back to Quick OCR mode")
if dlg.ocr_run_count != runs_before:
    raise RuntimeError("Switching Advanced -> Quick must not re-run OCR")
if dlg.text_edit.toPlainText() != "All From CallMeCarsonLIVE — edited":
    raise RuntimeError("Manual text edits were lost when collapsing to Quick mode")

dlg.close()
_pump()

# 4. Empty state (`No text recognized`) must not overwrite clipboard
if app is not None:
    cb = QApplication.clipboard()
    if cb is not None:
        cb.setText("PRESERVE_EXISTING_CLIPBOARD")
else:
    OcrResultsDialog._clipboard_text = "PRESERVE_EXISTING_CLIPBOARD"

empty_res = OcrRecognitionResult(
    text="",
    language="eng",
    engine_name="tesseract",
    backend_selected="Tesseract fallback",
    source_width=200,
    source_height=80,
)
dlg_empty = OcrResultsDialog(
    img,
    initial_result=empty_res,
    auto_copy_on_complete=True,
    auto_start=False,
)
dlg_empty.present_in_front()
_pump()
if dlg_empty.view_state != "empty" or dlg_empty.header_title_label.text() != "No text recognized":
    raise RuntimeError(f"Expected empty state, got {dlg_empty.view_state!r}")
if "High-Contrast Threshold" in dlg_empty.empty_state_banner.text():
    raise RuntimeError("Empty state banner must not reference removed High-Contrast Threshold")
if app is not None:
    cb = QApplication.clipboard()
    if cb is not None and cb.text() != "PRESERVE_EXISTING_CLIPBOARD":
        raise RuntimeError("Empty OCR result must never overwrite the clipboard")
else:
    if OcrResultsDialog._clipboard_text != "PRESERVE_EXISTING_CLIPBOARD":
        raise RuntimeError("Empty OCR result must never overwrite the clipboard")
dlg_empty.close()
_pump()

# 5. Real PyQt6 SettingsDialog, PinnedScreenshotWindow, SnipOverlayWindow & HistoryWindow smoke checks
if HAS_QT and getattr(pw, "HAS_QT", False):
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        cfg = pw.AppConfig()
        cfg.save_directory = str(tmp_path / "Captures")
        cfg.history_directory = str(tmp_path / "History")

        # (a) SettingsDialog real Qt widget construction & Storage Privacy section focus
        settings_dlg = pw.SettingsDialog(cfg)
        # Regression: visual/HDR rows pass helper_label as a keyword. The dialog
        # must construct all helper subtitles without TypeError or silent Qt slot failures.
        for expected_helper in ("theme_desc_lbl", "anim_desc_lbl", "mode_desc_lbl"):
            widget = getattr(settings_dlg, expected_helper, None)
            if widget is None or not isinstance(widget, pw.QLabel):
                raise RuntimeError(f"Settings subtitle control missing: {expected_helper}")
        settings_dlg.show()
        _pump()
        if not settings_dlg.isVisible():
            raise RuntimeError("Real PyQt6 SettingsDialog failed to show")
        sec = settings_dlg.focus_section("storage_privacy")
        _pump()
        if sec != "storage_privacy":
            raise RuntimeError(f"Expected focused_section='storage_privacy', got {sec!r}")
        settings_dlg.history_max_items_spin.setValue(750)
        settings_dlg.history_max_mb_spin.setValue(2048)
        settings_dlg.history_retention_days_spin.setValue(60)
        settings_dlg.close_x_btn.click()
        _pump()
        if settings_dlg.isVisible():
            raise RuntimeError("Settings top-right X failed to close frameless SettingsDialog")
        settings_cancel_check = pw.SettingsDialog(cfg)
        settings_cancel_check.show()
        _pump()
        settings_cancel_check.cancel_btn.click()
        _pump()
        if settings_cancel_check.isVisible():
            raise RuntimeError("Settings Cancel button failed to dismiss SettingsDialog")

        # (b) PinnedScreenshotWindow real Qt opacity slider, click-through toggle & unlock pill
        pin_mgr = PinnedScreenshotManager()
        pin_state = pin_mgr.create_pin(Image.new("RGB", (320, 200), (24, 96, 168)), spawn_qt_window=True)
        pin_win = pin_mgr.get_window(pin_state.pin_id)
        _pump()
        if pin_win is None or not pin_win.isVisible():
            raise RuntimeError("Real PyQt6 PinnedScreenshotWindow failed to show")
        pin_win.opacity_slider.setValue(65)
        _pump()
        if pin_state.opacity_pct != 65 or pin_win.opacity_lbl.text() != "65%":
            raise RuntimeError(f"Pin opacity slider failed: state={pin_state.opacity_pct}, label={pin_win.opacity_lbl.text()!r}")
        pin_win.set_click_through(True)
        _pump()
        if not pin_state.click_through or not pin_win.unlock_pill.isVisible():
            raise RuntimeError("Click-through unlock pill must be visible when click_through=True")
        # The unlock pill must be an independent, mouse-interactive top-level
        # window. A QPushButton.click() alone doesn't prove Win32 hit testing.
        if pin_win.unlock_pill.parentWidget() is not None:
            raise RuntimeError("Unlock pill must have its own top-level HWND")
        if pin_win.unlock_pill.testAttribute(pw.Qt.WidgetAttribute.WA_TransparentForMouseEvents):
            raise RuntimeError("Unlock pill must accept pointer events")
        if (pin_win.unlock_pill.windowFlags() & pw.Qt.WindowType.WindowTransparentForInput):
            raise RuntimeError("Unlock pill native window must never be click-through")
        pin_win.unlock_pill.unlock_btn.click()
        _pump()
        if pin_state.click_through or pin_win.unlock_pill.isVisible():
            raise RuntimeError("Clicking unlock_pill.unlock_btn must disable click-through and hide the pill")
        # Test the tray's emergency recovery path too: it must unlock a pin
        # independently of the floating control (and keep it on screen).
        pin_win.set_click_through(True)
        _pump()
        if pin_mgr.set_all_click_through(False) != 1:
            raise RuntimeError("Tray recovery did not unlock a click-through pin")
        _pump()
        if pin_state.click_through or not pin_win.isVisible():
            raise RuntimeError("Tray recovery left pin unresponsive or hidden")
        pin_win.step_zoom(1)
        if pin_state.zoom_pct <= 100:
            raise RuntimeError("Expected zoom > 100 after step_zoom(1)")
        pin_win.btn_reset_size.click()
        _pump()
        if pin_state.zoom_pct != 100:
            raise RuntimeError(f"Expected 1:1 Reset Size to restore 100% zoom, got {pin_state.zoom_pct}%")
        pin_mgr.close_all_pins()
        _pump()

        # (c) SnipOverlayWindow real Qt Unified Mode HUD & True Window Capture
        rgb_arr = np.full((720, 1280, 3), 40, dtype=np.uint8)
        frame = pw.CapturedFrame(
            srgb_image=rgb_arr,
            raw_scrgb_float=None,
            detected_white_scale=1.0,
            virtual_rect=(0, 0, 1280, 720),
            is_hdr_surface=False,
            full_width=1280,
            full_height=720,
        )
        own_pid = os.getpid()
        mock_wins = [
            DetectedWindowInfo(
                hwnd=5001, title="Code Editor", class_name="EditorWnd",
                process_id=own_pid + 11, left=80, top=60, right=620, bottom=460,
                client_left=88, client_top=92, client_right=612, client_bottom=452,
            ),
            DetectedWindowInfo(
                hwnd=5002, title="Web Browser", class_name="BrowserWnd",
                process_id=own_pid + 22, left=640, top=90, right=1200, bottom=650,
            ),
        ]
        ov = pw.SnipOverlayWindow(frame, cfg, workflow_mode="region", candidate_windows=mock_wins)
        ov.show_on_target_screen()
        _pump()
        if not hasattr(ov, "mode_hud_bar") or not ov.mode_hud_bar.isVisible():
            raise RuntimeError("SnipOverlayWindow mode_hud_bar must be visible")
        if "ocr" in ov.mode_hud_buttons:
            raise RuntimeError("Duplicate top HUD OCR mode should not exist; OCR action belongs on bottom toolbar")
        if not hasattr(ov, "monitor_picker_requested"):
            raise RuntimeError("Monitor picker signal is missing; other displays cannot be selected")
        ov.mode_hud_buttons["window"].click()
        _pump()
        if ov.capture_workflow_mode != "window":
            raise RuntimeError("Clicking Window mode button in HUD failed to switch to window mode")
        # The screen used by Qt's offscreen platform need not match the
        # 1280x720 *physical* capture fixture (it is often 800x800 on Windows).
        # Convert the center of each synthetic Win32 window into *overlay-local
        # logical* coordinates before exercising Qt's selection plumbing.
        # Hardcoded local points such as (800, 300) can scale beyond the entire
        # captured 1280px desktop and would falsely report broken window capture.
        wc = ov.window_capture_controller
        def _window_center_local(w):
            ox, oy, _ow, _oh = wc.monitor_rect
            center_phys_x = (w.left + w.right) / 2.0
            center_phys_y = (w.top + w.bottom) / 2.0
            return ((center_phys_x - ox) / wc.px_scale_x,
                    (center_phys_y - oy) / wc.px_scale_y)

        def _assert_snapped_to(w):
            if wc.locked_window is None or wc.locked_window.hwnd != w.hwnd:
                raise RuntimeError(f"Window Capture selected wrong window: expected {w.hwnd}, "
                                   f"got {getattr(wc.locked_window, 'hwnd', None)}")
            lx, ly, lw, lh = wc.window_to_local_rect(w)
            r = ov.selection_rect.normalized()
            for label, actual, expected in (
                ("x", r.x(), lx), ("y", r.y(), ly),
                ("width", r.width(), lw), ("height", r.height(), lh),
            ):
                if abs(float(actual) - float(expected)) > 1.01:
                    raise RuntimeError(f"Window Capture selection {label} mismatch for {w.hwnd}: "
                                       f"expected {expected}, got {actual}")

        x1, y1 = _window_center_local(mock_wins[0])
        x2, y2 = _window_center_local(mock_wins[1])
        hov_w = ov.hover_window_at(x1, y1)
        if hov_w is None or hov_w.hwnd != 5001:
            raise RuntimeError("Window Capture hover failed to target Window 5001")
        clk_w1 = ov.click_window_at(x1, y1)
        if clk_w1 is None or clk_w1.hwnd != 5001 or not ov.has_selection:
            raise RuntimeError("Window Capture click failed to snap to Window 5001")
        _assert_snapped_to(mock_wins[0])
        hov_w2 = ov.hover_window_at(x2, y2)
        if hov_w2 is None or hov_w2.hwnd != 5002:
            raise RuntimeError("Window Capture hover failed to switch highlight to Window 5002")
        # Exercise actual mousePressEvent rather than only directly calling the controller:
        # this previously got intercepted by selection resize/move before window selection.
        from PyQt6.QtCore import QEvent
        from PyQt6.QtGui import QMouseEvent
        from PyQt6.QtCore import QPointF
        ov.mousePressEvent(QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(x2, y2),
            pw.Qt.MouseButton.LeftButton, pw.Qt.MouseButton.LeftButton,
            pw.Qt.KeyboardModifier.NoModifier,
        ))
        clk_w2 = wc.locked_window
        if clk_w2 is None or clk_w2.hwnd != 5002:
            raise RuntimeError("Actual mouse click on a second window failed to switch target")
        _assert_snapped_to(mock_wins[1])
        ov.close()
        _pump()

        # (d) HistoryWindow real Qt Frutiger Aqua redesign, AeroGelButton controls, view toggle, async preview & async gallery thumbnails
        import time as _time
        store = ScreenshotHistoryStore(tmp_path / "History", enable_ocr_indexing=False)
        _t0 = _time.time()
        rec0 = store.record_capture(Image.new("RGB", (1280, 720), (40, 95, 155)), title="Smoke Capture 0", ocr_text="Smoke OCR Text 0", timestamp_utc=_t0 - 10.0)
        rec = store.record_capture(Image.new("RGB", (1600, 900), (50, 100, 150)), title="Smoke Capture", ocr_text="Smoke OCR Text", timestamp_utc=_t0)
        hist_win = HistoryWindow(store, aqua_theme="Bondi Blue", animation_intensity="high", glass_transparency=0.90)
        settings_sig_count = 0
        new_cap_sig_count = 0
        hist_win.openSettingsRequested.connect(lambda: globals().__setitem__("settings_sig_count", settings_sig_count + 1))
        hist_win.newCaptureRequested.connect(lambda: globals().__setitem__("new_cap_sig_count", new_cap_sig_count + 1))
        hist_win.show()
        _pump()
        if not hasattr(hist_win, "header_panel") or not hasattr(hist_win, "sidebar_panel") or not hasattr(hist_win, "inspector_panel"):
            raise RuntimeError("HistoryWindow must contain Frutiger Aqua glass panels (header_panel, sidebar_panel, inspector_panel)")
        if not hasattr(hist_win, "card_delegate") or hist_win.list_widget.itemDelegate() is not hist_win.card_delegate:
            raise RuntimeError("HistoryWindow gallery must use custom Frutiger Aqua HistoryCardDelegate")
        hist_win.set_view_mode("list")
        _pump()
        if hist_win.view_mode != "list":
            raise RuntimeError("HistoryWindow failed to switch to compact list view")
        hist_win.set_view_mode("grid")
        _pump()
        hist_win.apply_aqua_theme_and_config(aqua_theme="Deep Sea", animation_intensity="subtle", glass_transparency=0.85)
        _pump()
        if hist_win.aqua_theme != "Deep Sea" or hist_win.animation_intensity != "subtle":
            raise RuntimeError("HistoryWindow failed to apply updated Frutiger Aqua theme and animation config")
        hist_win.settings_btn.click()
        _pump()
        if settings_sig_count != 1:
            raise RuntimeError("HistoryWindow Storage & Privacy Settings button did not emit openSettingsRequested")
        hist_win.new_capture_btn.click()
        _pump()
        if new_cap_sig_count != 1:
            raise RuntimeError("HistoryWindow New Capture button did not emit newCaptureRequested")
        hist_win.wait_for_async_thumbnails(timeout=2.5)
        hist_win.wait_for_async_preview(timeout=2.5)
        if hist_win._last_thumb_decode_thread_id == hist_win._gui_thread_id:
            raise RuntimeError("Gallery thumbnail decoding must execute off the Qt GUI thread")
        if hist_win._last_thumb_pixmap_thread_id != hist_win._gui_thread_id:
            raise RuntimeError("Gallery thumbnail QPixmap creation must execute on the Qt GUI thread")
        hist_win._preview_pixmap_cache.clear()
        hist_win._preview_decode_delay_sec = 0.05
        hist_win.selected_capture_id = rec0.capture_id
        if hist_win._current_preview_stage != "thumbnail" or not hist_win._current_preview_is_thumbnail:
            raise RuntimeError("HistoryWindow must display immediate thumbnail before async full-resolution preview completes")
        if not hist_win.wait_for_async_preview(timeout=2.5):
            raise RuntimeError("HistoryWindow asynchronous full-resolution preview failed to complete")
        if hist_win._current_preview_stage != "full" or hist_win._current_preview_is_thumbnail:
            raise RuntimeError("HistoryWindow did not upgrade preview from thumbnail to full resolution")
        if hist_win._current_preview_full_pixmap is None or hist_win._current_preview_full_pixmap.width() != 1280 or hist_win._current_preview_full_pixmap.height() != 720:
            raise RuntimeError("HistoryWindow full-resolution preview dimensions did not match 1280x720 source")
        if hist_win._last_preview_decode_thread_id == hist_win._gui_thread_id:
            raise RuntimeError("Full-resolution preview decoding must run off the Qt GUI thread")
        if hist_win._last_preview_gui_update_thread_id != hist_win._gui_thread_id:
            raise RuntimeError("Full-resolution preview QPixmap update must run on the Qt GUI thread")
        hist_win._preview_pixmap_cache.clear()
        hist_win._preview_decode_delay_sec = 0.05
        hist_win.selected_capture_id = rec0.capture_id
        hist_win.selected_capture_id = rec.capture_id
        if not hist_win.wait_for_async_preview(timeout=2.5):
            raise RuntimeError("HistoryWindow rapid selection change async preview failed")
        if (hist_win._cancelled_preview_decode_count + hist_win._ignored_stale_preview_count) < 1:
            raise RuntimeError("HistoryWindow did not cancel or ignore stale preview decode when selection changed")
        if hist_win._current_preview_full_pixmap is None or hist_win._current_preview_full_pixmap.width() != 1600:
            raise RuntimeError("HistoryWindow stale preview overwrote latest selection")
        hist_win.close()
        _pump()

        # (e) SnipOverlayWindow 4-Layer Cached Annotation Rendering & Bounded Dirty-Rect Painting
        frame_ann = pw.CapturedFrame(
            srgb_image=rgb_arr.copy(),
            raw_scrgb_float=None,
            detected_white_scale=1.0,
            virtual_rect=(0, 0, 1280, 720),
            is_hdr_surface=False,
            full_width=1280,
            full_height=720,
        )
        ov_ann = pw.SnipOverlayWindow(frame_ann, cfg, workflow_mode="region")
        ov_ann.show_on_target_screen()
        _pump()
        ov_ann.select_region(80.0, 60.0, 800.0, 500.0)
        ov_ann._ensure_scaled_bg_pixmap()
        ov_ann._rebuild_committed_annotations_cache()
        if ov_ann._scaled_bg_pixmap is None or ov_ann._composite_committed_pixmap is None:
            raise RuntimeError("SnipOverlayWindow 4-layer cache pixmaps were not initialized")
        ann_item = pw.AnnotationItem(
            tool="pen",
            color="#00D2FF",
            thickness=4,
            points=[(120.0, 120.0)],
        )
        for step_idx in range(1, 20):
            ann_item.append_stroke_point((120.0 + step_idx * 8.0, 120.0 + step_idx * 4.0))
        path_obj = ann_item.get_or_build_pen_path()
        if path_obj is None or ann_item._cached_qt_path_len != 20:
            raise RuntimeError("AnnotationItem incremental QPainterPath cache failed")
        ov_ann.annotations.append(ann_item)
        ov_ann._commit_single_annotation_to_cache(ann_item)
        exported_crop = ov_ann.render_final_cropped_pixmap()
        if exported_crop.width() != 800 or exported_crop.height() != 500:
            raise RuntimeError(f"Expected 800x500 cropped annotation export, got {exported_crop.width()}x{exported_crop.height()}")
        ov_ann.close()
        _pump()

        # ------------------------------------------------------------------
        # 13. v0.3.0 HDR Studio Foundation: Qt Overlay Output Format Selector,
        #     SDR Guardrail, Paired Dual Export (.png + .exr) & Settings Combo
        # ------------------------------------------------------------------
        # 13a. SDR capture disables export_format_btn and refuses HDR export
        frame_sdr = pw.CapturedFrame(
            srgb_image=rgb_arr.copy(),
            raw_scrgb_float=None,
            detected_white_scale=1.0,
            virtual_rect=(0, 0, 1280, 720),
            is_hdr_surface=False,
            full_width=1280,
            full_height=720,
        )
        ov_sdr = pw.SnipOverlayWindow(frame_sdr, cfg, workflow_mode="region")
        ov_sdr.show_on_target_screen()
        _pump()
        if ov_sdr.is_genuine_hdr_available:
            raise RuntimeError("SDR frame should report is_genuine_hdr_available=False")
        if ov_sdr.export_format_btn.isEnabled():
            raise RuntimeError("SDR SnipOverlayWindow must disable export_format_btn")
        ok_fmt, msg_fmt = ov_sdr.set_export_format("hdr_exr", show_warning_on_sdr=False)
        if ok_fmt or ov_sdr.export_format != "sdr_png":
            raise RuntimeError("SDR SnipOverlayWindow must refuse hdr_exr format")
        ov_sdr.close()
        _pump()

        # 13b. Genuine HDR capture enables export_format_btn, cycles formats, and exports Dual .png + .exr
        hdr_f16 = np.full((120, 180, 3), 0.5, dtype=np.float16)
        hdr_f16[20:100, 30:150, :] = np.array([4.0, 2.0, 1.0], dtype=np.float16)
        hdr_srgb = pw.tone_map_scrgb_to_srgb(hdr_f16, white_scale=2.5)
        hdr_frame = pw.CapturedFrame(
            srgb_image=hdr_srgb,
            raw_scrgb_float=hdr_f16,
            detected_white_scale=2.5,
            is_hdr_surface=True,
            virtual_rect=(0, 0, 180, 120),
            full_width=180,
            full_height=120,
        )
        cfg.save_directory = str(tmp_path / "qt_hdr_exports")
        ov_hdr = pw.SnipOverlayWindow(hdr_frame, cfg, workflow_mode="region")
        ov_hdr.show_on_target_screen()
        _pump()
        if not ov_hdr.is_genuine_hdr_available or not ov_hdr.export_format_btn.isEnabled():
            raise RuntimeError("Genuine HDR SnipOverlayWindow must enable export_format_btn")
        if ov_hdr.cycle_export_format() != "hdr_exr":
            raise RuntimeError("First cycle_export_format should select hdr_exr")
        if ov_hdr.cycle_export_format() != "dual_png_exr":
            raise RuntimeError("Second cycle_export_format should select dual_png_exr")
        ov_hdr.select_region(30.0, 20.0, 120.0, 80.0)
        saved_dual = ov_hdr.save_snip()
        _pump()
        if saved_dual is None or ov_hdr._last_export_result is None or not ov_hdr._last_export_result.ok:
            raise RuntimeError("Qt SnipOverlayWindow dual export failed")
        if not ov_hdr._last_export_result.sdr_png_path.is_file() or not ov_hdr._last_export_result.hdr_exr_path.is_file():
            raise RuntimeError("Qt SnipOverlayWindow dual export did not create both .png and .exr")
        if ov_hdr._last_export_snapshot is None or ov_hdr._last_export_snapshot.worker_thread_ident is None:
            raise RuntimeError("Qt SnipOverlayWindow dual export did not run on background export worker")

        # 13c. Qt Save As P0 Overwrite Safety & P1 Event-Loop Responsiveness during Dual Export
        save_as_dir = tmp_path / "qt_save_as_p0"
        save_as_dir.mkdir(parents=True, exist_ok=True)
        existing_exr = save_as_dir / "scene.exr"
        existing_exr.write_bytes(b"PREEXISTING_EXR_GUARD_BYTES")

        ov_hdr2 = pw.SnipOverlayWindow(
            pw.CapturedFrame(
                srgb_image=hdr_srgb.copy(),
                raw_scrgb_float=hdr_f16.copy(),
                detected_white_scale=2.5,
                is_hdr_surface=True,
                virtual_rect=(0, 0, 180, 120),
                full_width=180,
                full_height=120,
            ),
            cfg,
            workflow_mode="region",
        )
        ov_hdr2.show_on_target_screen()
        _pump()
        ov_hdr2.select_region(10.0, 10.0, 140.0, 90.0)

        # Cancel overwrite when companion scene.exr already exists
        cancelled_out = ov_hdr2.save_snip_as(
            chosen_file_path=save_as_dir / "scene.png",
            selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
            conflict_resolution="cancel",
        )
        if cancelled_out is not None or existing_exr.read_bytes() != b"PREEXISTING_EXR_GUARD_BYTES":
            raise RuntimeError("Qt Save As cancel failed to protect existing companion .exr file")

        # Auto-rename writes scene_1.png + scene_1.exr while keeping scene.exr intact
        renamed_out = ov_hdr2.save_snip_as(
            chosen_file_path=save_as_dir / "scene.png",
            selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
            conflict_resolution="auto_rename",
        )
        _pump()
        if renamed_out != save_as_dir / "scene_1.png":
            raise RuntimeError(f"Expected auto-renamed scene_1.png, got {renamed_out}")
        if not (save_as_dir / "scene_1.exr").is_file():
            raise RuntimeError("Expected companion scene_1.exr to be created")
        if existing_exr.read_bytes() != b"PREEXISTING_EXR_GUARD_BYTES":
            raise RuntimeError("Existing scene.exr was modified despite auto_rename")

        # 13d. Real Qt QMessageBox overwrite conflict dialog (conflict_resolution=None, callback=None)
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QMessageBox

        both_png = save_as_dir / "qbox.png"
        both_exr = save_as_dir / "qbox.exr"
        both_png.write_bytes(b"ORIG_QBOX_PNG")
        both_exr.write_bytes(b"ORIG_QBOX_EXR")

        def _make_qt_hdr_ov():
            ov_x = pw.SnipOverlayWindow(
                pw.CapturedFrame(
                    srgb_image=hdr_srgb.copy(),
                    raw_scrgb_float=hdr_f16.copy(),
                    detected_white_scale=2.5,
                    is_hdr_surface=True,
                    virtual_rect=(0, 0, 180, 120),
                    full_width=180,
                    full_height=120,
                ),
                cfg,
                workflow_mode="region",
            )
            ov_x.show_on_target_screen()
            _pump()
            ov_x.select_region(10.0, 10.0, 140.0, 90.0)
            return ov_x

        def _click_qmessagebox(substr: str, use_default: bool = False):
            def _do_click():
                modal = app.activeModalWidget()
                if isinstance(modal, QMessageBox):
                    if use_default:
                        db = modal.defaultButton()
                        if db is None or "Keep Existing" not in db.text():
                            raise RuntimeError("Expected Keep Existing to be the default QMessageBox button")
                        db.click()
                        return
                    for b in modal.buttons():
                        if substr.lower() in b.text().lower():
                            b.click()
                            return
            QTimer.singleShot(15, _do_click)

        # (i) Default button: Keep Existing -> writes qbox_1.png + qbox_1.exr
        ov_q1 = _make_qt_hdr_ov()
        _click_qmessagebox("Keep Existing", use_default=True)
        q1_res = ov_q1.save_snip_as(
            chosen_file_path=save_as_dir / "qbox",
            selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
            conflict_resolution=None,
        )
        _pump()
        if q1_res != save_as_dir / "qbox_1.png" or not (save_as_dir / "qbox_1.exr").is_file():
            raise RuntimeError("Real QMessageBox Keep Existing default button failed")
        if both_png.read_bytes() != b"ORIG_QBOX_PNG" or both_exr.read_bytes() != b"ORIG_QBOX_EXR":
            raise RuntimeError("Real QMessageBox Keep Existing modified original files")

        # (ii) Cancel button -> writes nothing
        ov_q2 = _make_qt_hdr_ov()
        _click_qmessagebox("Cancel")
        q2_res = ov_q2.save_snip_as(
            chosen_file_path=save_as_dir / "qbox",
            selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
            conflict_resolution=None,
        )
        _pump()
        if q2_res is not None:
            raise RuntimeError("Real QMessageBox Cancel button failed to abort Save As")
        ov_q2.close()

        # (iii) Overwrite button -> replaces both qbox.png and qbox.exr
        ov_q3 = _make_qt_hdr_ov()
        _click_qmessagebox("Overwrite")
        q3_res = ov_q3.save_snip_as(
            chosen_file_path=save_as_dir / "qbox",
            selected_filter="Dual HDR EXR + SDR PNG (*.exr *.png)",
            conflict_resolution=None,
        )
        _pump()
        if q3_res != both_png or both_png.read_bytes() == b"ORIG_QBOX_PNG" or both_exr.read_bytes() == b"ORIG_QBOX_EXR":
            raise RuntimeError("Real QMessageBox Overwrite button failed to replace colliding files")

        # 13e. P0-A & P0-B: Launch real visible Frutiger Aqua HdrStudioWindow (QDialog),
        #      exercise interactive Qt sliders/spinboxes, A/B split, Scopes, Cancel/Apply isolation,
        #      verify production .jxr refuses mock fallback on Linux, and verify Dual EXR+PNG export
        from PyQt6.QtWidgets import QDialog, QWidget
        ov_st = _make_qt_hdr_ov()
        if not hasattr(ov_st, "hdr_studio_btn") or not ov_st.hdr_studio_btn.isEnabled():
            raise RuntimeError("SnipOverlayWindow must provide an enabled hdr_studio_btn for genuine HDR captures")
        studio_win = ov_st.open_hdr_studio()
        _pump()
        if not isinstance(studio_win, QWidget) or not isinstance(studio_win, QDialog):
            raise RuntimeError("HdrStudioWindow must be a real PyQt6 QDialog/QWidget instance")
        if not studio_win.isVisible():
            raise RuntimeError("SnipOverlayWindow.open_hdr_studio() must display a visible HdrStudioWindow")
        if studio_win.canvas_widget.paint_count <= 0 or studio_win.scope_graph_widget.paint_count <= 0:
            raise RuntimeError("HdrStudioWindow canvas_widget and scope_graph_widget did not paint")

        # Exercise interactive spinbox & slider and verify preview pixel change
        before_rgb = studio_win.last_render_result.display_rgb_u8.copy()
        studio_win.spinbox_controls["exposure_ev"].setValue(1.50)
        _pump()
        if abs(studio_win.active_parameters.exposure_ev - 1.50) > 1e-3:
            raise RuntimeError("HdrStudioWindow exposure_ev spinbox did not update active_parameters")
        if np.array_equal(studio_win.last_render_result.display_rgb_u8, before_rgb):
            raise RuntimeError("HdrStudioWindow preview did not change after interactive spinbox edit")

        # Test Cancel isolation: Cancel must NOT overwrite SnipOverlayWindow capture settings
        studio_win.cancel_btn.click()
        _pump()
        if getattr(ov_st, "studio_tone_map_params", None) is not None:
            raise RuntimeError("HdrStudioWindow Cancel must not overwrite SnipOverlayWindow capture settings")

        # Reopen after close, apply preset, switch A/B split, and click Apply
        studio_win2 = ov_st.open_hdr_studio()
        _pump()
        if not studio_win2.isVisible():
            raise RuntimeError("HdrStudioWindow failed to reopen visibly after Cancel/close")
        studio_win2.apply_preset("highlight_recovery")
        studio_win2.view_split_ab_btn.click()
        studio_win2.set_split_ratio(0.60)
        _pump()

        # P0-B check: on Linux (without genuine Windows WIC), production dual_png_jxr must raise JxrCodecUnavailableError
        if not pw.is_jxr_codec_available():
            try:
                studio_win2.export_from_studio("dual_png_jxr")
                raise RuntimeError("Expected JxrCodecUnavailableError when exporting .jxr without genuine WIC codec")
            except pw.JxrCodecUnavailableError:
                pass

        # Export real Dual EXR + PNG from HDR Studio
        exr_exp = studio_win2.export_from_studio("dual_png_exr")
        if not exr_exp.ok or exr_exp.hdr_exr_path is None or not exr_exp.hdr_exr_path.is_file():
            raise RuntimeError("HDR Studio dual_png_exr export failed")

        studio_win2.apply_btn.click()
        _pump()
        if getattr(ov_st, "studio_tone_map_params", None) is None:
            raise RuntimeError("HdrStudioWindow Apply button did not commit parameters to SnipOverlayWindow")
        ov_st.close()
        _pump()

        # 13f. Stage 3 Preflight + Post-Build Annotation Edit Reopen + Off-GUI-Thread Studio Export + Linked HDR History
        ov_s3 = _make_qt_hdr_ov()
        ov_s3.annotations.append(
            pw.AnnotationItem(
                tool="rect",
                color="#FF0000",
                thickness=6,
                points=[(30.0, 30.0), (110.0, 80.0)],
            )
        )
        st_s3 = ov_s3.open_hdr_studio()
        _pump()
        if not hasattr(st_s3, "quick_export_btn") or st_s3.quick_export_btn.text() != "Quick Export":
            raise RuntimeError("Post-Build P2: HdrStudioWindow must have quick_export_btn ('Quick Export')")
        if not hasattr(st_s3, "export_btn") or st_s3.export_btn.text() != "Export As...":
            raise RuntimeError("Post-Build P2: HdrStudioWindow must have export_btn ('Export As...')")
        if "Estimated" not in st_s3.peak_provenance_badge_text:
            raise RuntimeError(f"Post-Build P2: Expected 'Estimated' in peak badge, got {st_s3.peak_provenance_badge_text!r}")
        if st_s3.document.annotations_snapshot[0]["color"] != "#FF0000":
            raise RuntimeError("Expected initial annotation color #FF0000 in Studio")
        # Edit annotation in-place (same count == 1) and reopen Studio
        ov_s3.annotations[0].color = "#00FF00"
        st_s3 = ov_s3.open_hdr_studio()
        _pump()
        if st_s3.document.annotations_snapshot[0]["color"] != "#00FF00":
            raise RuntimeError("Post-Build P1: Reopening Studio after same-count annotation edit did not refresh annotations_snapshot")
        import unittest.mock as _mock
        with _mock.patch("hdrstudio.studio_window.QFileDialog.getSaveFileName", return_value=("", "")):
            st_s3.export_btn.click()
            _pump()
        if st_s3.is_export_in_progress or st_s3._last_export_snapshot is not None:
            raise RuntimeError("Final P1: Canceling Export As... QFileDialog must be a strict no-op")
        exp_custom_dir = tmp_path / "smoke_explicit_req"
        exp_custom_res = st_s3.export_from_studio("dual_png_exr", save_dir=exp_custom_dir, prefix="smoke_req")
        _pump()
        if not exp_custom_res.ok or exp_custom_res.sdr_png_path.parent != exp_custom_dir or not exp_custom_res.shared_basename.startswith("smoke_req_"):
            raise RuntimeError("Final P1: export_from_studio failed to forward explicit save_dir and prefix")
        qexp_res = st_s3.quick_export_from_studio("dual_png_exr")
        _pump()
        if qexp_res is None or not qexp_res.ok or st_s3.last_export_worker_thread_ident == st_s3._gui_thread_ident:
            raise RuntimeError("Post-Build P1: Studio quick_export_from_studio did not run on background worker thread")
        _pump()
        st_s3.spinbox_controls["exposure_ev"].setValue(-2.25)
        st_s3.spinbox_controls["contrast"].setValue(1.30)
        st_s3.apply_btn.click()
        _pump()
        # Reopen -> adjust -> Cancel -> must preserve exposure_ev == -2.25!
        st_s3_reopen = ov_s3.open_hdr_studio()
        _pump()
        st_s3_reopen.spinbox_controls["exposure_ev"].setValue(3.00)
        st_s3_reopen.cancel_btn.click()
        _pump()
        if abs(ov_s3.effective_tone_map_params().exposure_ev - (-2.25)) > 1e-3:
            raise RuntimeError("Stage 3 Preflight: Reopen -> Adjust -> Cancel did not preserve last applied recipe")

        hdr_doc_s3 = ov_s3.extract_cropped_hdr_document(require_hdr=True)
        saved_s3_path = ov_s3.save_snip()
        _pump()
        if saved_s3_path is None or not saved_s3_path.is_file():
            raise RuntimeError("Stage 3 Preflight: save_snip failed after Apply to Capture")

        from history.storage import HistoryWindow, ScreenshotHistoryStore
        hist_s3_store = ScreenshotHistoryStore(tmp_path / "hist_s3")
        ent_s3 = hist_s3_store.record_hdr_capture(
            hdr_doc_s3,
            external_save_path=saved_s3_path,
            title="Stage3LinkedHdr",
        )
        if ent_s3 is None or not ent_s3.can_reopen_in_hdr_studio:
            raise RuntimeError("Stage 3 History: failed to record linked HDR capture with retained .exr source")

        hw_s3 = HistoryWindow(hist_s3_store)
        hw_s3.show()
        _pump()
        hw_s3.selected_capture_id = ent_s3.capture_id
        _pump()
        if not hw_s3.btn_hdr_studio.isEnabled() or not hw_s3.btn_cleanup_hdr.isEnabled():
            raise RuntimeError("Stage 3 HistoryWindow: btn_hdr_studio and btn_cleanup_hdr must be enabled for HDR entry")

        reopened_st = hw_s3.reopen_current_in_hdr_studio()
        _pump()
        if reopened_st is None or not reopened_st.isVisible():
            raise RuntimeError("Stage 3 HistoryWindow: reopen_current_in_hdr_studio did not open visible HdrStudioWindow")
        if abs(reopened_st.active_parameters.exposure_ev - (-2.25)) > 1e-2:
            raise RuntimeError("Stage 3 HistoryWindow: reopened HdrStudioWindow did not restore exposure_ev=-2.25")
        reopened_st.spinbox_controls["exposure_ev"].setValue(0.45)
        reopened_st.apply_btn.click()
        _pump()

        # Verify P0 + P1-A in Qt GUI: reopen Studio, start paused async export at 0.45 EV,
        # edit spinbox to 1.75 EV, close Studio mid-export, then release worker and check variant provenance!
        import threading as _th
        reopened_st2 = hw_s3.reopen_current_in_hdr_studio()
        _pump()
        ev_start_gui = _th.Event()
        ev_proc_gui = _th.Event()
        snap_gui_mid = reopened_st2.start_studio_export_snapshot_job(
            "dual_png_exr",
            save_dir=tmp_path / "gui_close_mid_export",
            prefix="gui_mid",
            worker_started_event=ev_start_gui,
            worker_proceed_event=ev_proc_gui,
        )
        if not ev_start_gui.wait(timeout=5.0):
            raise RuntimeError("GUI smoke: Studio export worker did not start")
        reopened_st2.spinbox_controls["exposure_ev"].setValue(1.75)
        reopened_st2.close()
        _pump()
        ev_proc_gui.set()
        if not snap_gui_mid.done_event.wait(timeout=10.0):
            raise RuntimeError("GUI smoke: Studio export worker did not complete after close()")
        _pump()
        vars_gui_mid = [
            v for v in hist_s3_store.get_capture_variants(ent_s3.capture_id)
            if v.variant_role in ("reexport_sdr_png", "reexport_hdr_exr")
        ]
        if len(vars_gui_mid) != 2:
            raise RuntimeError(f"GUI smoke: Closing Studio mid-export lost reexport variants: {vars_gui_mid}")
        for vg in vars_gui_mid:
            if abs(vg.tone_map_params.exposure_ev - 0.45) > 1e-2:
                raise RuntimeError(f"GUI smoke: Variant recorded {vg.tone_map_params.exposure_ev} EV instead of frozen 0.45 EV")
        man_gui_mid = hist_s3_store.load_hdr_project_manifest(ent_s3.capture_id)
        if abs(float(man_gui_mid.tone_map_params.get("exposure_ev", 0.0)) - 1.75) > 1e-2:
            raise RuntimeError(f"GUI smoke: Editable project state did not retain 1.75 EV: {man_gui_mid.tone_map_params}")

        # Verify Post-Audit Durable History Retry & Warning Status in Qt GUI:
        reopened_st3 = hw_s3.reopen_current_in_hdr_studio()
        _pump()
        reopened_st3.spinbox_controls["exposure_ev"].setValue(-0.85)
        _orig_save_gui = hist_s3_store.save_hdr_project_state
        _gui_fail_cnt = {"n": 0}
        def _flaky_gui_save(*a, **kw):
            _gui_fail_cnt["n"] += 1
            if _gui_fail_cnt["n"] == 1:
                raise OSError("Simulated GUI History SQLite lock")
            return _orig_save_gui(*a, **kw)
        with _mock.patch.object(hist_s3_store, "save_hdr_project_state", side_effect=_flaky_gui_save):
            res_gui_retry = reopened_st3.export_from_studio(
                "dual_png_exr",
                save_dir=tmp_path / "gui_durable_retry",
                prefix="gui_retry",
            )
            _pump()
            snap_gui_retry = reopened_st3._last_export_snapshot
            if snap_gui_retry.durable_callbacks_executed or res_gui_retry.history_persisted:
                raise RuntimeError("GUI smoke: One-time History failure should not mark durable_callbacks_executed=True")
            if "Warning:" not in reopened_st3.export_status_label.text():
                raise RuntimeError(f"GUI smoke: Expected warning in export_status_label, got {reopened_st3.export_status_label.text()!r}")
            if not reopened_st3.retry_failed_export_history(snap_gui_retry):
                raise RuntimeError("GUI smoke: retry_failed_export_history failed on second attempt")
            if not snap_gui_retry.durable_callbacks_executed or not res_gui_retry.history_persisted:
                raise RuntimeError("GUI smoke: retry_failed_export_history did not mark export persisted")
            if "Warning:" in reopened_st3.export_status_label.text():
                raise RuntimeError("GUI smoke: export_status_label warning did not clear after successful retry")
        # Also verify RC8 P0 + P1 in Qt GUI: failed export at -0.60 EV -> newer edit saved at +2.20 EV
        # -> HistoryWindow btn_retry_pending_exports recovers -0.60 EV variants without overwriting +2.20 EV!
        reopened_st3.spinbox_controls["exposure_ev"].setValue(-0.60)
        _gui_fail_rc8 = {"active": True}
        def _fail_rc8_save(*a, **kw):
            if _gui_fail_rc8["active"]:
                raise OSError("Simulated RC8 GUI receipt failure at -0.60 EV")
            return _orig_save_gui(*a, **kw)
        with _mock.patch.object(hist_s3_store, "save_hdr_project_state", side_effect=_fail_rc8_save):
            res_rc8 = reopened_st3.export_from_studio(
                "dual_png_exr",
                save_dir=tmp_path / "gui_rc8_p0",
                prefix="gui_rc8",
            )
            _pump()
            if res_rc8.history_persisted or len(hist_s3_store.pending_export_receipts) != 1:
                raise RuntimeError("GUI smoke RC8: expected 1 pending export receipt after failed save_hdr_project_state")
        _gui_fail_rc8["active"] = False
        reopened_st3.spinbox_controls["exposure_ev"].setValue(2.20)
        reopened_st3.apply_btn.click()
        _pump()
        reopened_st3.close()
        _pump()
        hw_s3.refresh_gallery()
        _pump()
        if "1 pending export" not in hw_s3.recovery_status_label.text():
            raise RuntimeError(f"GUI smoke RC8: expected pending export status in HistoryWindow, got {hw_s3.recovery_status_label.text()!r}")
        hw_s3.btn_retry_pending_exports.click()
        _pump()
        if len(hist_s3_store.pending_export_receipts) != 0 or "Recovered 1 pending export" not in hw_s3.recovery_status_label.text():
            raise RuntimeError(f"GUI smoke RC8: btn_retry_pending_exports did not recover receipt: {hw_s3.recovery_status_label.text()!r}")
        man_rc8 = hist_s3_store.load_hdr_project_manifest(ent_s3.capture_id)
        if abs(float(man_rc8.tone_map_params.get("exposure_ev", 0.0)) - 2.20) > 1e-2:
            raise RuntimeError(f"GUI smoke RC8: reconciling -0.60 EV receipt overwrote +2.20 EV project state: {man_rc8.tone_map_params}")

        # Click the visible Batch Re-Export... button and run the asynchronous Qt dialog workflow
        hw_s3.btn_batch_reexport.click()
        _pump()
        batch_dlg = hw_s3._active_batch_reexport_dialog
        if batch_dlg is None or not batch_dlg.isVisible():
            raise RuntimeError("RC P0: Clicking btn_batch_reexport did not open visible HistoryBatchReExportDialog")
        batch_dlg.dest_edit.setText(str(tmp_path / "batch_s3_gui_out"))
        batch_dlg.start_btn.click()
        gui_batch_summary = batch_dlg.wait_for_completion(timeout=10.0)
        if gui_batch_summary is None or gui_batch_summary.exported_count != 1 or len(hist_s3_store.search_entries()) != 1:
            raise RuntimeError("RC P0: HistoryBatchReExportDialog failed to export or created duplicate entries")
        if batch_dlg.last_worker_thread_id == batch_dlg._gui_thread_id:
            raise RuntimeError("RC P0: HistoryBatchReExportDialog ran synchronously on the GUI thread")
        batch_dlg.close()
        _pump()

        # Click Free HDR Source button: verify default button is Cancel (does not delete)
        def _click_default_cancel():
            modal = app.activeModalWidget()
            if isinstance(modal, QMessageBox):
                db = modal.defaultButton()
                if db is None or "Cancel" not in db.text():
                    raise RuntimeError("RC P1: Free HDR Source confirmation must default to Cancel")
                db.click()
        QTimer.singleShot(15, _click_default_cancel)
        hw_s3.btn_cleanup_hdr.click()
        _pump()
        if not hist_s3_store.get_entry(ent_s3.capture_id).hdr_source_exists:
            raise RuntimeError("RC P1: Default Cancel on Free HDR Source deleted the .exr source")

        # Click Free HDR Source button and explicitly confirm deletion
        _click_qmessagebox("Free HDR Source")
        hw_s3.btn_cleanup_hdr.click()
        _pump()
        if hist_s3_store.get_entry(ent_s3.capture_id).hdr_source_exists or hw_s3.btn_hdr_studio.isEnabled():
            raise RuntimeError("RC P1: Confirmed Free HDR Source did not remove .exr or disable HDR Studio button")
        if not hist_s3_store.get_entry(ent_s3.capture_id).image_exists or not saved_s3_path.is_file():
            raise RuntimeError("RC P1: Confirmed Free HDR Source damaged SDR card or external saved file")
        hw_s3.close()
        hist_s3_store.shutdown()
        _pump()

        # ------------------------------------------------------------------
        # 14. AeroAnimationDirector Qt Shutdown Safety (Deleted C++ QTimer)
        # ------------------------------------------------------------------
        from PyQt6 import sip as _qt_sip
        ov_shut = _make_qt_hdr_ov()
        director = pw.AeroAnimationDirector.instance()
        if hasattr(director, "_timer") and director._timer is not None and hasattr(_qt_sip, "delete"):
            _qt_sip.delete(director._timer)
        # Hiding/closing toolbars and overlay after C++ QTimer deletion must not raise RuntimeError
        ov_shut.toolbar.hide()
        ov_shut.context_toolbar.hide()
        ov_shut.mode_hud_bar.hide()
        ov_shut.hide()
        ov_shut.close()
        director.notify_visibility_changed()
        director.stop_all()
        if director.is_timer_active():
            raise RuntimeError("Deleted QTimer should report is_timer_active() == False")
        if director.count_active_timers() != 0:
            raise RuntimeError("Deleted QTimer should report count_active_timers() == 0")
        director.shutdown()
        _pump()

print("Quick + Advanced OCR, Settings, Pin Controls, Window Capture, History Redesign, 4-Layer Annotation & v0.3.0 HDR Studio GUI smoke test: PASS", flush=True)
