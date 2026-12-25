Prismwake v0.2.0 — Production Hybrid RapidOCR + Tesseract Fallback & Release-Gated Packaging
============================================================================================

This ZIP is the complete, self-contained v0.2.0 source and Windows build project.

What is included and verified:

1. Production Hybrid Offline OCR Service (`ocr/backends.py`, `ocr/engine.py`, `Prismwake.py`):
   - Single production entry point (`recognize_production_ocr` / `HybridOcrOrchestrator`) wired
     across ALL user-facing and background OCR flows:
       * Compact Quick OCR & Advanced OCR (`OcrWorkerJob.run()`, `OcrResultsDialog.start_recognition()`)
       * Retry Recognition (Quick & Advanced)
       * System tray `Text Capture (Offline OCR)` & Editor `Text (OCR)` button
       * Asynchronous screenshot-history OCR indexing (`_on_overlay_capture_completed`)
       * Screenshot-history gallery OCR (`open_history_window`)
       * Release-gating packaged-EXE self-test (`--write-ocr-verify-file --require-neural`)
   - Primary Neural Backend (`RapidOcrBackend`): Local CPU ONNX Runtime (`CPUExecutionProvider`)
     inference using staged, SHA-256-verified PP-OCR ONNX models (`rapidocr_models/`) with
     verified character-set language support (English + Italian) and zero runtime network calls.
   - Automatic Fallback Backend (`TesseractOcrBackend`): Region-aware offline Tesseract
     (`tesseract.exe` + `eng`/`ita.traineddata`) with connected-component white-core & Fisher
     text-island detection, single-pass stacked ROI recognition for multi-pill HUDs and vivid
     menus, bounded non-deadlocking subprocess pipe draining, and partial-result salvage.

2. Two-Mode Progressively Disclosed OCR Interface (`ocr/engine.py`):
   - Compact Quick OCR (Default): Frameless, non-modal Frutiger Aqua floating panel positioned
     near the capture selection with a single clean editable text view, word-count badge,
     `Offline OCR · EN` footer badge, `Expand` button, and prominent `Copy` button.
   - Advanced OCR (On Demand via `Expand`): Resizable workspace with screenshot preview and
     clickable line boxes, line list, Language selector, Optimization Mode selector,
     `Automatic image optimization · Offline OCR` badge, explicit backend indicator
     (`Backend: RapidOCR (ONNX CPU)` vs `Backend: Tesseract fallback`), Retry Recognition,
     Copy All, Copy Selected, Save Text, and opt-in diagnostic bundle export.

3. Release-Gated Windows Packaging (`build_windows_oneclick.ps1`, `.github/workflows/build-windows.yml`):
   - Automatically provisions a project-local `.venv_build` (using Python 3.12/3.13/3.11 without
     modifying your global Python 3.14 installation), installs pinned `rapidocr` and `onnxruntime`,
     stages and verifies ONNX weights via `tools/stage_rapidocr_models.py --strict`, bundles
     all modules/DLLs/models in PyInstaller, and runs the 5-gate packaged-EXE self-test.

WINDOWS BUILD & VERIFICATION PROCEDURE:
   1. Extract the complete ZIP into a fresh folder on Windows 10/11.
   2. Close any running Prismwake instances (including in the system tray).
   3. Double-click `build_windows_oneclick.bat` (or run `build_windows_oneclick.ps1`).
   4. Inspect the printed 5-point Offline OCR Backend Self-Test Summary:
        - RapidOCR installed        : PASS
        - models verified           : PASS
        - neural EXE inference      : PASS
        - Tesseract fallback        : PASS
        - offline cache-cleared test: PASS
   5. Run `dist\Prismwake.exe` and test Text Capture (`Ctrl+Shift+O` or editor `Text (OCR)`).
