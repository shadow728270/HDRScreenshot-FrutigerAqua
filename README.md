# Prismwake v0.3.0 (`HDR Studio`) — Windows HDR Screenshot, Non-Destructive HDR Studio & Offline OCR Suite

[Download Prismwake.exe for Windows](https://github.com/shadow728270/HDRScreenshot-FrutigerAqua/releases/latest/download/Prismwake.exe) · [Release notes and checksums](https://github.com/shadow728270/HDRScreenshot-FrutigerAqua/releases/latest)

**Prismwake v0.3.0 (`HDR Studio`)** is a desktop HDR/SDR screenshot capture, non-destructive HDR tone-mapping studio, floating pin utility, searchable linked HDR/SDR history gallery, and offline neural/Tesseract OCR application for Windows 10 and Windows 11, styled with an authentic **Frutiger Aqua / Aero Gel** visual system.

---

## Key Capabilities in v0.3.0 (`HDR Studio`)

### 1. Non-Destructive HDR Core & Lossless Float Export (`hdrstudio`)
- **Scene-Referred Linear scRGB (`1.0 == 80.0 nits`, Rec.709 / sRGB Primaries, D65)**:
  - Captures genuine 16-bit/32-bit IEEE-754 floating-point desktop surfaces (`DXGI_FORMAT_R16G16B16A16_FLOAT`) and preserves full scene luminance headroom above `1.0` (`80 nits`) and wide-gamut (`WCG`) negative scRGB excursions without premature 8-bit SDR clipping.
  - Strictly validates HDR surface provenance (`validate_genuine_hdr_source`): 8-bit SDR captures are never mislabeled or exported as fake HDR files.
- **Single & Dual Export Modes with Explicit Commit-Boundary State Machine (`ExportLifecycleState`)**:
  - **SDR PNG (`.png`)**: Tone-mapped 8-bit sRGB PNG with full parameter & annotation parity, peak-channel highlight roll-off, perceptual highlight cross-talk desaturation, and wide-gamut negative scRGB gamut compression.
  - **HDR OpenEXR (`.exr`)**: Scanline OpenEXR v2 (`HALF` float16 or `FLOAT` float32, `NONE`/`RLE`/`ZIPS`/`ZIP` compression) with embedded chromaticities, `whiteLuminance`, and Prismwake capture metadata. Stores unmodified scene-linear scRGB (`1.0 == 80 nits`) with strict `os.fsync`, parent-directory sync, and readback verification.
  - **Windows HDR JPEG XR (`.jxr`)**: Genuine Windows Imaging Component (`WIC`, `CLSID_WICWmpEncoder`) 64bpp/128bpp float `.jxr` container when native Windows WIC float support is present (`probe_jxr_codec_capabilities()`).
  - **Dual Export (`dual_png_exr` / `dual_png_jxr`)**: Atomically writes paired `.png` + `.exr` (or `.png` + `.jxr`) files sharing a synchronized stem with full pre-write conflict inspection (`Keep Existing & Save Copy`, `Overwrite`, `Cancel`), mid-commit `.rollback_bak` restoration if cancelled during `COMMITTING_FILES`, and post-commit late-cancel immunity once `FILES_COMMITTED` is reached.

### 2. Interactive Frutiger Aqua `HdrStudioWindow` & Pixel-Accurate Linear-scRGB Compositor (`hdrstudio/studio_window.py`, `hdrstudio/hdr_compositor.py`)
- **Non-Destructive Tone-Mapping Engine**:
  - Four tone-mapping operators: **Exact SDR + Highlight Knee (`sdr_exact_knee`)**, **ITU-R BT.2390 EETF (`bt2390_eetf`)**, **ACES Filmic (`aces_filmic`)**, and **Reinhard Extended (`reinhard_extended`)**.
  - Continuous controls with paired `ResettableAquaSlider` + `QDoubleSpinBox` widgets (double-click any slider to reset to capture default):
    - `sdr_white_nits` (`80..480` nits), `exposure_ev` (`-4.0..+4.0` EV), `highlights` (`-100..+100`), `shadows` (`-100..+100`), `contrast` (`0.50..2.00`), `saturation` (`0.00..2.00`), `knee_start` (`0.50..0.98`), `max_headroom` (`1.5..25.0`), `highlight_desaturation` (`0.00..1.00`), and `annotation_reference_white_nits` (`80..2000` nits).
- **Linear-scRGB Annotation & Filter Compositing (Rect & Freehand Brush Modes)**:
  - Composites vector strokes (`pen`, `line`, `arrow`, `rect`, `ellipse`, `callout`, `text`), flood-fill masks (`fill`), and region filters (`redact`, `blur`, `pixelate`) in both rectangular (`shape_mode="rect"`) and freehand brush (`shape_mode="brush"`, `*_brush`) modes directly in linear-scRGB float space while preserving untouched HDR pixels bit-for-bit.
- **Real-Time Log-Nits Luminance Scopes & SDR Clipping Overlay**:
  - 64-bin log-nits histogram (`0.1` to `10,000` nits) with vertical reference markers (`80 nits`, `SDR White`, `Target Peak`), dynamic range telemetry (`Min`, `Mean`, `P50`, `P90`, `P99`, `Peak` nits, `% > SDR White`), and toggleable SDR clipping overlay (amber single-channel clip, coral-red full-white clip). Uncalibrated HDR peak estimates (`1000 nits`) are explicitly labeled `Estimated`.
- **A/B Split Comparison & Presets**:
  - Single Slot A, Single Slot B, interactive draggable Split `A|B` wipe (`0.05..0.95`), Difference amplification view, Hold-for-Reference (`Space`), Copy `A->B` / `B->A`, Swap `A<->B`, and Linked Exposure.
  - 5 built-in read-only factory presets (`Natural SDR`, `Vivid Gaming HDR`, `UI & Text Clarity`, `Highlight Recovery`, `Cinema Warmth`) plus custom user preset CRUD and JSON import/export.

### 3. Linked HDR/SDR Screenshot History, Fail-Closed Redaction & Write-Ahead Receipt Journaling (`history/storage.py`)
- **SQLite Schema v3 (`HISTORY_SCHEMA_VERSION = 3`) with Pre-Migration `.bak` Backup**:
  - Automatically backs up existing v0.2.0 `history.db` to `history.db.v2.bak` and `history.db.bak` prior to migrating to Schema v3 (`captures` + `capture_variants` + `capture_projects` + `deleted_captures` + `pending_journal_failures`).
  - **One Logical History Entry Per Capture**: Saving `SDR PNG`, `HDR EXR`, `HDR JXR`, `Dual (PNG+EXR / PNG+JXR)`, or re-exporting from History links all file variants to the same `capture_id` without creating duplicate gallery cards.
- **Non-Destructive Project Persistence, Fail-Closed Redaction & Write-Ahead Receipt Recovery**:
  - Retains managed float16 `.exr` HDR sources (`hdr_sources/`) and versioned JSON project manifests (`projects/`, `HDR_PROJECT_MANIFEST_SCHEMA_VERSION = 1`) storing `ToneMapParameters`, crop/monitor metadata, `project_revision`, and all 18 canonical annotation properties (including JSON-safe `base64_v1` `compressed_mask` and `ndarray_v1` `mask`).
  - **Fail-Closed Permanent Redaction**: Any `redact` (`rect` or `brush`) annotation saved to History is staged to a temporary `.exr`, read back and verified, backed up, and atomically replaced into `{capture_id}_source.exr` before committing manifest or SQLite metadata (`PermanentRedactionPersistenceError`).
  - **Readback-Verified Write-Ahead Receipt Journal (`PENDING_EXPORT_RECEIPT_SCHEMA_VERSION = 1`)**: Writes, flushes, `fsync`s, atomically replaces, parent-directory syncs, and reads back `PendingHistoryExportReceipt` before entering the SQLite/manifest History transaction (`HistoryReceiptPersistenceError`), removes it upon History commit, and reconciles leftover receipts on startup and `HistoryWindow` open with crash-window idempotency, monotonic `project_revision` checks, and non-destructive quarantine (`pending_exports/quarantine/`).

---

## Automated Verification Suites

```bash
# 1. Compile all modules with zero warnings/errors
python3 -W error -m py_compile Prismwake.py history/storage.py hdrstudio/hdr_compositor.py hdrstudio/export_pipeline.py hdrstudio/exr_io.py hdrstudio/document.py tests/test_prismwake_v030.py

# 2. Run the v0.3.0 HDR Foundation, Studio, Windows Integration, Post-Build, Real-World HDR/WCG, Export-Integrity, Receipt-Reconciliation & Stabilization tests
QT_QPA_PLATFORM=offscreen python3 tests/test_prismwake_v030.py

# 3. Run the combined headless regression runner (v0.2.0 + v0.3.0 suites + RapidOCR & Tesseract gates)
python3 tests/run_headless_tests.py

# 4. Run GUI smoke test (Overlay, OCR, Pins, History, 4-Layer Annotations & HDR Studio)
QT_QPA_PLATFORM=offscreen python3 tests/smoke_qt_gui.py

# 5. Run standalone HDR & WCG capture validation probe (synthetic + physical Windows 11 probe)
python3 tools/validate_windows_hdr_capture.py
```


## Verification Status (2026-12-10)

- **Linux Headless & Offscreen Qt Suites**: Combined headless runner (`tests/run_headless_tests.py`, covering both v0.2.0 and v0.3.0 suites), `py_compile -W error`, `tests/smoke_qt_gui.py`, root contract suites (`test_legacy_updater_contract.py`, `test_prismwake_v013.py`, `test_prismwake_v014.py`), and synthetic TestUFO HDR/WCG probe (`tools/validate_windows_hdr_capture.py`).
- **Requires Native Windows 11**: Native PyQt6 GUI smoke, NTFS `mklink /J` junction & file-sharing-violation checks, one-click EXE build + offline neural OCR verification, live DXGI scRGB capture, and native WIC `.jxr` encoding.
