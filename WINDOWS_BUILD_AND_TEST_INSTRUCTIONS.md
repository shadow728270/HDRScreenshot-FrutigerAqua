# Prismwake v0.3.0 RC (`HDR Studio`) — Windows Build, Packaging & Verification Guide (`WINDOWS_BUILD_AND_TEST_INSTRUCTIONS.md`)

This guide documents the Windows build scripts, offline neural/Tesseract OCR model staging pipeline, automated test suites, and manual Windows 11 HDR verification checklist for **Prismwake v0.3.0 RC (`HDR Studio`)**.

## 1. Verified Tests (Linux Container / Offscreen PyQt6) vs. Windows-Only Hardware Tests

| Test Suite / Verification Stage | Command / Entrypoint | Verified in Linux Container | Requires Physical Windows 10/11 HDR Machine | What It Verifies |
| :--- | :--- | :--- | :--- | :--- |
| **v0.3.0 HDR Studio & Linked History Suite (`146` tests)** | `python -u tests\test_prismwake_v030.py` (Headless & `QT_QPA_PLATFORM=offscreen`) | **Verified on Linux (`146 / 146 PASS` x2); Native Windows PyQt6 NOT RUN** | Also runs in Step `[4/7]` of Windows build | Linear `scRGB` color science, OpenEXR v2 round-trips, 4 tone-mapping operators, log-nits scopes, A/B split, preset CRUD, linear-scRGB annotation compositing & permanent redaction, honest WIC `.jxr` capability probing, per-monitor hardware-ID profiles, Stage 3 Preflight (`Apply to Capture` across Save/Quick Save/Save As/Copy/Pin + Reopen/Cancel isolation), SQLite Schema v3 migration with `.bak` backup, linked variants, non-destructive Studio reopening from History, **`HistoryBatchReExportDialog` (`btn_batch_reexport.click()`) off-thread workflow & Cancel**, **`Free HDR Source` (`btn_cleanup_hdr.click()`) confirmation defaulting to Cancel**, and **`0.3.0` / `0.3.0 RC` version metadata**. |
| **Combined Headless Regression Suite (`223` tests)** | `python -u tests\run_headless_tests.py` | **Verified on Linux (`223 / 223 PASS`: `77` v0.2.0 + `146` v0.3.0); Native Windows NOT RUN** | Runs in Step `[4/7]` of Windows build | Full v0.2.0 OCR, Pinned Screenshots, Smart Capture Modes, History Redesign, 4-Layer Annotation Performance, Single-EXE Updater Transition (`0.1.4 -> 0.2.0 -> 0.3.0 -> 0.3.1`), plus all 146 v0.3.0 tests (including `test_117`–`test_146` crash/recovery, ownership-verified immediate rollback, TOCTOU narrowing, and UI stabilization tests). |
| **Real PyQt6 GUI Smoke Test (`Sections 1..13f`)** | `python -u tests\smoke_qt_gui.py` | **Verified (`PASS` under `QT_QPA_PLATFORM=offscreen`)** | **Windows-Only for native `qwindows.dll` DPI & DWM glass** | Instantiates and clicks through real `PyQt6` `OcrResultsDialog`, `SettingsDialog`, `PinnedScreenshotWindow`, `SnipOverlayWindow`, `HdrStudioWindow`, `HistoryWindow`, and `HistoryBatchReExportDialog` widgets. |
| **Live Win32 DXGI `scRGB` Float Capture & DisplayConfig SDR White Level** | `capture\hdr_dxgi_backend.py` / `Prismwake.py` | Tested via synthetic float16/float32 `CapturedFrame` fixtures | **Windows-Only (Requires physical HDR display)** | Captures live `DXGI_FORMAT_R16G16B16A16_FLOAT` desktop frames and queries `DISPLAYCONFIG_DEVICE_INFO_GET_SDR_WHITE_LEVEL`. |
| **Live Win32 COM `windowscodecs.dll` (`.jxr`) Float Encode/Decode** | `hdrstudio\jxr_wic.py` | Capability probe & 8-bit downgrade rejection verified (`test_18`) | **Windows-Only (Requires Windows `windowscodecs.dll`)** | Negotiates `64bppRGBAHalf` / `128bppRGBAFloat` via `CLSID_WICWmpEncoder` and verifies lossless float round-trip. |
| **Standalone PyInstaller Single-EXE Build (`dist\Prismwake.exe` v0.3.0.0)** | `START_BUILD_KEEP_OPEN.cmd` / `build_windows_oneclick.ps1` | Not applicable on Linux | **Windows-Only (Steps `[5/7]`–`[7/7]`)** | Packages `dist\Prismwake.exe` with `prismwake_version_info.txt` (`0.3.0.0`), runs `dist\Prismwake.exe --write-ocr-verify-file dist\ocr_verify.json --require-neural`, and writes `dist\Prismwake.exe.sha256`. |

---

## 2. One-Click Windows Build & Packaging (`START_BUILD_KEEP_OPEN.cmd`)

1. Extract `Prismwake_v0.3.0_RC_Full_Project.zip` into a new, empty folder on your Windows 11 HDR PC (do not overwrite your existing v0.2.0 installation).
2. Exit any running Prismwake instance from the system tray.
3. Double-click **`START_BUILD_KEEP_OPEN.cmd`** (which runs `powershell -NoProfile -ExecutionPolicy Bypass -File build_windows_oneclick.ps1` and keeps the console window open).
4. Verify that `dist\Prismwake.exe` (`FileVersion 0.3.0.0`), `dist\Prismwake.exe.sha256`, and `dist\ocr_verify.json` are generated and all 7 build stages report `PASS`.

---

## 3. Comprehensive Windows 11 HDR Manual Test Session Checklist

1. **Version & Tray Sanity**:
   - Run `dist\Prismwake.exe --version` (or inspect `dist\Prismwake.exe` File Properties -> Details) and confirm it reports **`0.3.0 RC` / `0.3.0.0`**.
2. **Live HDR Capture & `HdrStudioWindow`**:
   - Press `Ctrl+Shift+X` on an active HDR monitor, drag a selection region across bright HDR content, and click **`✦ HDR Studio`**.
   - Verify the **Log-Nits Luminance Histogram (`0.1..10,000` nits)**, **SDR Clipping Overlay**, **A/B Split wipe**, **Tone-Mapping sliders/spinboxes**, and **Presets**.
   - Adjust `Exposure (EV)` and `Highlights`, click **Apply to Capture**, and confirm the overlay preview updates immediately and that `Save`, `Quick Save`, `Save As`, `Copy`, and `Pin` all match the applied Studio rendering.
   - Export `Dual (PNG + EXR)` and `Dual (PNG + JXR)` and verify both pairs write cleanly to disk.
3. **Linked History, Studio Reopening, Batch Re-Export & Source Cleanup**:
   - Open **Screenshot History** from the tray menu and confirm your capture appears as a **single card** with `[HDR Source • SDR • EXR • Project]` badges.
   - Click **`✦ HDR Studio`** in History to reopen the capture from its retained `.exr` source, switch presets, and click **Apply to Capture**.
   - Select multiple History cards and click **`Batch Re-Export...`**: verify the **`HistoryBatchReExportDialog`** opens, shows the count of retained HDR originals vs. SDR-only captures, lists both built-in and custom user presets, updates the progress bar asynchronously without freezing the gallery, and supports **Cancel Job**.
   - Click **`Free HDR Source`** on an HDR item: confirm the warning dialog defaults to **Cancel** (pressing Enter or clicking Cancel leaves the `.exr` untouched), then click **Free HDR Source** and verify the `.exr` is removed while the SDR screenshot card and any externally saved files remain intact.
---

## 4. Repeatable Acceptance Procedure & Native Windows 11 Gates (RC8 Stabilized v7 — 2026-12-13)

### Automated Pre-Release Acceptance Commands (Run from a Clean ZIP Extraction)
1. `python -W error -m py_compile Prismwake.py hdrstudio\*.py history\*.py ocr\*.py tests\*.py tools\*.py` (or POSIX glob on Linux)
2. `python -u tests\test_prismwake_v030.py` (run twice consecutively; expect `146 / 146 PASS`)
3. `python -u tests\run_headless_tests.py` (expect `223 / 223 PASS`: `77` v0.2.0 + `146` v0.3.0)
4. `python -u tests\smoke_qt_gui.py` (Linux: `QT_QPA_PLATFORM=offscreen`)
5. `python -u tools\validate_windows_hdr_capture.py` (Windows 11 HDR PC: add `--live`)

### Native Windows 11 Acceptance Gates (NOT RUN on Linux)
The following checks **cannot** be completed on Linux and remain **NOT RUN / REQUIRED** before final Windows 11 release sign-off:
1. **Native PyQt6 GUI Smoke**: Run `python -u tests\smoke_qt_gui.py` and `python -u tests\test_prismwake_v030.py` under native Windows PyQt6.
2. **NTFS Junctions & Sharing Violations**: Verify `mklink /J` rejection (`test_87`, `test_99`, `test_106`) and real Windows file-lock (`ERROR_SHARING_VIOLATION` / `PermissionError`) behavior during export overwrite/rollback (`test_101`), batch SDR fallback (`test_102`), and History cleanup/delete (`test_103`, `test_106`).
3. **One-Click Windows EXE Build & Offline Neural OCR**: Run `START_BUILD_KEEP_OPEN.cmd` / `build_windows_oneclick.ps1` and verify bundled RapidOCR ONNX offline inference + Tesseract fallback.
4. **Live Windows 11 DXGI scRGB Capture**: Run `python tools\validate_windows_hdr_capture.py --live` on a physical Windows 11 HDR display and verify `FP16_SURFACE_CONFIRMED` and `ABOVE_SDR_PIXELS_CONFIRMED`.
5. **Native Windows WIC `.jxr` Encoding**: Verify `test_18` native WIC `.jxr` write/read-back without 8-bit downgrade on Windows 11.
