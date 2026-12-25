"""
Prismwake v0.2.0 — SQLite + FTS5 Screenshot History Storage & Frutiger Aqua Gallery UI
======================================================================================
Features:
  - Persistent SQLite + FTS5 Screenshot History store with automatic corruption recovery,
    schema migration, retention enforcement, and non-blocking background OCR indexing.
  - Authentic Frutiger Aqua / Aero Gel `HistoryWindow` gallery matching the main Prismwake
    interface:
      * Layered translucent Frutiger Aqua glass panels (`AquaGlassPanel`) and bounded
        low-resolution animated optical water & caustic background synchronized to the
        shared ~30 FPS `AeroAnimationDirector` clock (paused automatically when hidden,
        minimized, closed, or when Animation Intensity is Off / Safe Mode).
      * Genuine `AeroGelButton` controls with smooth 240ms hover sweeps, centered inward
        silicone-gel compression, elastic rebound, moving specular highlights, and click
        water ripples across all primary, secondary, and destructive ruby actions.
      * 3-Region Gallery Layout + Top Header Bar:
          1. Top Header Bar: Title, live item count badge, instant debounced search bar
             (`Ctrl+F`) with clear button, 5-mode sort selector, Grid / Compact List view
             toggle, `New Capture`, and `Storage & Privacy Settings`.
          2. Left Filter & Storage Sidebar: Frutiger Aqua category filter pills (`All Captures`,
             `★ Favorites`, `Recent (7 Days)`, `Recognized Text`) with live item counts,
             structured Storage & Privacy liquid meter card, and visually separated
             destructive cleanup actions (`Delete Selected`, `Clear Non-Favorites`, `Clear History...`).
          3. Center Screenshot Gallery: Custom-painted rounded Frutiger Aqua glass screenshot
             cards (`HistoryCardDelegate`) with crisp aspect-ratio-preserving thumbnails,
             hover lift & cyan glow, selected double-rim glow, interactive favorite star
             badge, OCR indicator pill, and clean empty / no-results states.
          4. Right Preview & Actions Inspector: Large undistorted aspect-ratio screenshot
             preview well, capture metadata badges, Recognized Text (OCR) glass card, and
             logically grouped `AeroGelButton` actions.
      * High-Performance Large-History Pipeline:
          - Bounded LRU `QPixmap` thumbnail cache + viewport-prioritized lazy batch loading.
          - Bounded LRU full-preview `QPixmap` cache + instant progressive thumbnail preview
            with cancellable asynchronous full-resolution image decoding.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import zlib
import json
import math
import io
import os
import re
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

try:
    from PyQt6.QtCore import (
        QEasingCurve,
        QElapsedTimer,
        QEvent,
        QObject,
        QPoint,
        QPointF,
        QRect,
        QRectF,
        QSize,
        Qt,
        QTimer,
        QVariantAnimation,
        pyqtSignal,
    )
    from PyQt6.QtGui import (
        QAction,
        QBrush,
        QColor,
        QCursor,
        QFont,
        QFontMetrics,
        QIcon,
        QImage,
        QKeySequence,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPixmap,
        QRadialGradient,
        QShortcut,
    )
    from PyQt6.QtWidgets import (
        QAbstractItemView,
        QApplication,
        QComboBox,
        QDialog,
        QFileDialog,
        QFrame,
        QHBoxLayout,
        QInputDialog,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QMenu,
        QMessageBox,
        QPlainTextEdit,
        QPushButton,
        QSplitter,
        QStyle,
        QStyledItemDelegate,
        QVBoxLayout,
        QWidget,
    )
    try:
        from PyQt6.QtCore import QCoreApplication
    except Exception:
        QCoreApplication = QApplication  # type: ignore[misc,assignment]
    try:
        from PyQt6.QtWidgets import QCheckBox, QProgressBar
    except Exception:
        class QCheckBox(QPushButton):  # type: ignore[no-redef]
            def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
                super().__init__(text, parent)
                self.setCheckable(True)
        class QProgressBar(QWidget):  # type: ignore[no-redef]
            def __init__(self, parent: Optional[QWidget] = None) -> None:
                super().__init__(parent)
                self._min, self._max, self._val = 0, 1, 0
            def setRange(self, mn: int, mx: int) -> None: self._min, self._max = int(mn), int(mx)
            def setValue(self, v: int) -> None: self._val = int(v)
            def value(self) -> int: return self._val
            def maximum(self) -> int: return self._max
    HAS_QT = True
except Exception:
    HAS_QT = False


HISTORY_SCHEMA_VERSION: int = 3
HDR_PROJECT_MANIFEST_SCHEMA_VERSION: int = 1
PENDING_EXPORT_RECEIPT_SCHEMA_VERSION: int = 1
PROJECT_UPDATE_TX_SCHEMA_VERSION: int = 1


class HistoryReceiptPersistenceError(RuntimeError):
    """Raised when a pending or write-ahead History export receipt cannot be durably written, synced, and verified on disk."""


class PermanentRedactionPersistenceError(RuntimeError):
    """Raised when a permanent HDR redaction cannot be scrubbed, verified, and atomically replaced in the retained OpenEXR source."""


VALID_PROJECT_TX_PHASES: Tuple[str, ...] = (
    "prepared",
    "applying",
    "sqlite_committed",
    "completed",
    "rolled_back",
    "rollback_failed",
)


class HistoryDatabaseOperationalError(OSError):
    """
    Raised when History SQLite startup, quarantine preservation, or pre-migration backup
    encounters a non-corruption operational failure (e.g. database locked/busy, permission denied,
    disk full, I/O error, or failed backup verification). Never silently quarantines or deletes
    a healthy database on operational failure.
    """


def _is_sqlite_corruption_error(exc: BaseException) -> bool:
    """
    Strictly distinguishes confirmed SQLite file corruption from transient/operational errors
    such as `database is locked`, `database is busy`, permission denied, readonly, disk full,
    or generic I/O failure.
    """
    if isinstance(exc, (PermissionError, FileNotFoundError)):
        return False
    msg = str(exc or "").strip().lower()
    operational_tokens = (
        "database is locked",
        "database table is locked",
        "database is busy",
        "readonly",
        "read-only",
        "permission denied",
        "access is denied",
        "disk i/o error",
        "database or disk is full",
        "no space left",
        "unable to open database file",
        "cannot open",
        "sharing violation",
    )
    if any(tok in msg for tok in operational_tokens):
        return False
    corruption_tokens = (
        "database disk image is malformed",
        "file is not a database",
        "file is encrypted or is not a database",
        "invalid sqlite file header",
        "pragma quick_check failed",
        "malformed",
        "corrupt",
    )
    if isinstance(exc, sqlite3.DatabaseError) and any(tok in msg for tok in corruption_tokens):
        return True
    return False


def _validate_root_ancestry_no_reparse(root_dir: Path) -> None:
    """
    Validates that `root_dir` and every existing ancestor component above it do not traverse
    through a symlink, junction, or Windows reparse point.
    (Excludes well-known OS-level macOS/POSIX root symlinks like `/var` or `/tmp` only if
    they are top-level single-component OS mounts; any user-created symlink component fails.)
    """
    expanded = Path(root_dir).expanduser()
    # Walk from filesystem root down to expanded, checking every existing component
    parts = expanded.parts
    if not parts:
        raise UnsafeHistoryPathError(f"Empty History root path: {root_dir!r}")
    cur = Path(parts[0])
    for idx in range(1, len(parts)):
        cur = cur / parts[idx]
        if cur.exists() or _is_symlink_or_reparse_point(cur):
            if _is_symlink_or_reparse_point(cur):
                # Allow OS-managed top-level /var or /tmp symlinks on macOS only if not the root_dir itself
                if idx == 1 and cur != expanded and str(cur) in ("/var", "/tmp", "/etc"):
                    continue
                raise UnsafeHistoryPathError(
                    f"History root ancestry component '{cur}' is a symlink, junction, or reparse point."
                )


def _batch_claim_exclusive_stub(dest_path: Path) -> Tuple[int, int]:
    """Atomically creates a 0-byte reservation stub via O_CREAT|O_EXCL and returns (st_dev, st_ino)."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(dest_path), flags, 0o600)
    try:
        fst = os.fstat(fd)
        return (int(fst.st_dev), int(fst.st_ino))
    finally:
        os.close(fd)


def _batch_cleanup_owned_stub(dest_path: Path, expected_stub_dev_ino: Optional[Tuple[int, int]]) -> None:
    """Unlinks `dest_path` ONLY if it is still a 0-byte regular file with matching (st_dev, st_ino)."""
    if expected_stub_dev_ino is None:
        return
    try:
        if dest_path.is_symlink():
            return
        st = os.lstat(str(dest_path))
        if int(st.st_size) == 0 and (int(st.st_dev), int(st.st_ino)) == expected_stub_dev_ino:
            dest_path.unlink(missing_ok=True)
    except OSError:
        pass


def _batch_hash_file_sha256_and_size(path: Path) -> Optional[Tuple[str, int]]:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        h = hashlib.sha256()
        sz = 0
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
                sz += len(chunk)
        return (h.hexdigest().lower(), sz)
    except OSError:
        return None


def _batch_reserve_target_for_policy(
    dest_root: Path,
    stem: str,
    ext_suf: str,
    policy: str,
) -> Tuple[Optional[Path], Optional[Tuple[str, int]], Optional[Tuple[int, int]]]:
    """
    Prepares a single-file batch destination (`dest_root / f"{stem}{ext_suf}"`) under
    `policy` (`skip`, `rename`, or `overwrite`):
      - `skip`: atomically claims `stem + ext_suf` via O_CREAT|O_EXCL; returns `(None, None, None)` if it exists.
      - `rename`: atomically claims `stem + ext_suf` or `stem_2`, `stem_3`, ... via O_CREAT|O_EXCL.
      - `overwrite`: if `stem + ext_suf` exists, snapshots `(sha256, size)` baseline; otherwise
        atomically claims a 0-byte stub via O_CREAT|O_EXCL so a competing writer cannot silently sneak in.
    Returns `(target_path, expected_original_identity, expected_stub_dev_ino)`.
    """
    dest_root.mkdir(parents=True, exist_ok=True)
    base_target = dest_root / f"{stem}{ext_suf}"
    if policy == "skip":
        try:
            stub_di = _batch_claim_exclusive_stub(base_target)
            return (base_target, None, stub_di)
        except FileExistsError:
            return (None, None, None)
    if policy == "rename":
        try:
            stub_di = _batch_claim_exclusive_stub(base_target)
            return (base_target, None, stub_di)
        except FileExistsError:
            pass
        suf_i = 2
        while True:
            cand = dest_root / f"{stem}_{suf_i}{ext_suf}"
            try:
                stub_di = _batch_claim_exclusive_stub(cand)
                return (cand, None, stub_di)
            except FileExistsError:
                suf_i += 1
    # policy == "overwrite"
    try:
        stub_di = _batch_claim_exclusive_stub(base_target)
        return (base_target, None, stub_di)
    except FileExistsError:
        base_id = _batch_hash_file_sha256_and_size(base_target)
        return (base_target, base_id, None)


def _batch_publish_temp_with_conflict_protection(
    tmp_p: Path,
    dst_p: Path,
    *,
    conflict_policy: Optional[str] = None,
    expected_original_identity: Optional[Tuple[str, int]] = None,
    expected_stub_dev_ino: Optional[Tuple[int, int]] = None,
    rename_base_stem: Optional[str] = None,
) -> Path:
    """
    Publishes `tmp_p` to `dst_p` while enforcing conflict/ownership checks when `conflict_policy`
    is provided:
      - `skip`: requires `dst_p` to still be our exact 0-byte `(st_dev, st_ino)` stub; otherwise
        preserves `dst_p` untouched and raises `FileExistsError`.
      - `rename`: if `dst_p` is still our exact 0-byte stub, publishes there; if another writer
        replaced/claimed `dst_p`, preserves `dst_p` untouched and atomically claims & publishes to
        the next free suffixed filename (`<base_stem>_<N><suffix>`).
      - `overwrite`: verifies `dst_p` still matches `expected_original_identity` (if pre-existing)
        or our exact 0-byte `(st_dev, st_ino)` stub (if newly created); otherwise preserves `dst_p`
        untouched and raises `ExportDestinationOwnershipConflictError`.
    """
    if conflict_policy is None:
        os.replace(str(tmp_p), str(dst_p))
        _sync_parent_directory(dst_p.parent)
        return dst_p

    from hdrstudio.export_pipeline import ExportDestinationOwnershipConflictError

    pol = str(conflict_policy).strip().lower()

    def _is_our_stub(path: Path, exp_di: Optional[Tuple[int, int]]) -> bool:
        if exp_di is None:
            return False
        try:
            if path.is_symlink():
                return False
            st = os.lstat(str(path))
            return int(st.st_size) == 0 and (int(st.st_dev), int(st.st_ino)) == exp_di
        except OSError:
            return False

    if pol == "overwrite":
        if dst_p.is_symlink():
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to overwrite '{dst_p.name}': destination became a symlink."
            )
        if expected_original_identity is not None:
            live_id = _batch_hash_file_sha256_and_size(dst_p)
            if live_id is None or live_id != expected_original_identity:
                raise ExportDestinationOwnershipConflictError(
                    f"Refusing to overwrite '{dst_p.name}': destination changed after preflight approval."
                )
        elif expected_stub_dev_ino is not None:
            if not _is_our_stub(dst_p, expected_stub_dev_ino):
                raise ExportDestinationOwnershipConflictError(
                    f"Refusing to publish '{dst_p.name}': reserved destination was claimed by another writer."
                )
        else:
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to overwrite '{dst_p.name}': missing verified preflight baseline identity."
            )
        os.replace(str(tmp_p), str(dst_p))
        _sync_parent_directory(dst_p.parent)
        return dst_p

    if pol == "skip":
        if not _is_our_stub(dst_p, expected_stub_dev_ino):
            raise FileExistsError(
                f"Skipped '{dst_p.name}': destination was claimed by another writer before publish."
            )
        os.replace(str(tmp_p), str(dst_p))
        _sync_parent_directory(dst_p.parent)
        return dst_p

    if pol == "rename":
        if _is_our_stub(dst_p, expected_stub_dev_ino):
            os.replace(str(tmp_p), str(dst_p))
            _sync_parent_directory(dst_p.parent)
            return dst_p
        # Competing writer claimed or replaced `dst_p`: preserve `dst_p` untouched and claim next free suffix.
        base_stem = str(rename_base_stem or dst_p.stem)
        suf_ext = dst_p.suffix
        suf_i = 2
        while True:
            cand = dst_p.parent / f"{base_stem}_{suf_i}{suf_ext}"
            try:
                cand_di = _batch_claim_exclusive_stub(cand)
            except FileExistsError:
                suf_i += 1
                continue
            if _is_our_stub(cand, cand_di):
                try:
                    os.replace(str(tmp_p), str(cand))
                except BaseException:
                    _batch_cleanup_owned_stub(cand, cand_di)
                    raise
                _sync_parent_directory(cand.parent)
                return cand
            suf_i += 1

    raise ValueError(f"Unsupported conflict_policy for batch publish: {conflict_policy!r}")


def _atomic_copy_file_verified(
    src_path: Path,
    dest_path: Path,
    *,
    conflict_policy: Optional[str] = None,
    expected_original_identity: Optional[Tuple[str, int]] = None,
    expected_stub_dev_ino: Optional[Tuple[int, int]] = None,
    rename_base_stem: Optional[str] = None,
    resolved_dest_out: Optional[List[Path]] = None,
) -> int:
    """
    Atomically copies `src_path` to `dest_path` using an exclusively created sibling temp file,
    verifies SHA-256 and byte count before and after `os.replace`, and preserves any existing
    `dest_path` byte-for-byte on copy, disk-full, or verification failure.
    """
    src_p = Path(src_path)
    dst_p = Path(dest_path)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    h_src = hashlib.sha256()
    src_size = 0
    tmp_p = dst_p.parent / f".{dst_p.name}.copy_tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(tmp_p), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f_dst, open(src_p, "rb") as f_src:
            while True:
                chunk = f_src.read(65536)
                if not chunk:
                    break
                f_dst.write(chunk)
                h_src.update(chunk)
                src_size += len(chunk)
            f_dst.flush()
            try:
                os.fsync(f_dst.fileno())
            except OSError as fs_exc:
                if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                    raise
        # Verify temp file size and SHA-256 before publishing
        h_tmp = hashlib.sha256()
        tmp_size = 0
        with open(tmp_p, "rb") as f_chk:
            while True:
                chunk = f_chk.read(65536)
                if not chunk:
                    break
                h_tmp.update(chunk)
                tmp_size += len(chunk)
        if tmp_size != src_size or h_tmp.hexdigest() != h_src.hexdigest():
            raise OSError(f"Verified copy mismatch for '{dst_p}' (src={src_size}, tmp={tmp_size}).")
        actual_dst = _batch_publish_temp_with_conflict_protection(
            tmp_p,
            dst_p,
            conflict_policy=conflict_policy,
            expected_original_identity=expected_original_identity,
            expected_stub_dev_ino=expected_stub_dev_ino,
            rename_base_stem=rename_base_stem,
        )
        if resolved_dest_out is not None:
            resolved_dest_out.append(actual_dst)
        return src_size
    except BaseException:
        try:
            if tmp_p.exists():
                tmp_p.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class UnsafeHistoryPathError(PermissionError):
    """
    Raised when the configured History root, a managed History subdirectory
    (`images`, `thumbnails`, `hdr_sources`, `projects`, `pending_exports`,
    `project_tx_journals`, or their `quarantine` children), or a managed target
    file is a symbolic link, Windows junction, or Windows reparse point, or
    resolves outside the configured History root.
    """


class ProjectTransactionError(RuntimeError):
    """Raised when a multi-file + SQLite History project update transaction fails."""


class ProjectTransactionUnresolvedError(ProjectTransactionError, PermanentRedactionPersistenceError):
    """
    Raised when `save_hdr_project_state()` is called for a capture that has an unresolved or
    rollback-failed project transaction journal requiring recovery first.
    """


class ProjectRollbackError(ProjectTransactionError, PermanentRedactionPersistenceError):
    """
    Raised when a History project update fails AND rolling back one or more mutated live files
    or SQLite rows also fails. Preserves `.bak` backups and the transaction journal on disk.
    """
    def __init__(
        self,
        message: str,
        *,
        commit_error: Optional[BaseException] = None,
        rollback_error: Optional[BaseException] = None,
        capture_id: str = "",
        tx_id: str = "",
    ) -> None:
        super().__init__(message)
        self.commit_error = commit_error
        self.rollback_error = rollback_error
        self.capture_id = capture_id
        self.tx_id = tx_id


ALLOWED_PROJECT_TX_ROLES: Tuple[str, ...] = ("exr", "preview", "thumbnail", "manifest")
_PROJECT_TX_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
ALLOWED_PRIOR_SQLITE_KEYS: frozenset = frozenset(
    {"captures_row", "capture_projects_row", "capture_variants_rows", "revision_seq"}
)
ALLOWED_CAPTURES_COLS: frozenset = frozenset(
    {
        "capture_id",
        "timestamp_utc",
        "date_iso",
        "image_path",
        "thumbnail_path",
        "external_save_path",
        "width",
        "height",
        "file_size_bytes",
        "favorite",
        "title",
        "ocr_available",
        "ocr_text",
        "capture_mode",
        "schema_version",
        "is_hdr_capture",
        "has_hdr_source",
        "hdr_source_path",
        "project_manifest_path",
        "hdr_capture_uid",
        "tone_map_mode",
        "tone_map_params_json",
        "source_peak_nits",
        "sdr_white_nits",
        "monitor_id",
        "color_space",
        "project_revision",
    }
)
ALLOWED_CAPTURE_PROJECTS_COLS: frozenset = frozenset(
    {
        "capture_id",
        "schema_version",
        "hdr_capture_uid",
        "hdr_source_path",
        "project_manifest_path",
        "crop_metadata_json",
        "tone_map_params_json",
        "annotations_json",
        "annotation_white_nits",
        "project_revision",
        "updated_at",
    }
)
ALLOWED_CAPTURE_VARIANTS_COLS: frozenset = frozenset(
    {
        "variant_id",
        "capture_id",
        "variant_role",
        "format_code",
        "file_path",
        "file_size_bytes",
        "width",
        "height",
        "is_managed",
        "preset_id",
        "tone_map_params_json",
        "annotations_json",
        "annotation_white_nits",
        "created_at",
    }
)


_WINDOWS_RESERVED_DEVICE_NAMES: frozenset = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _validate_raw_tx_path_string(raw_path: str, label: str) -> str:
    raw_in = str(raw_path or "")
    if not raw_in or not raw_in.strip():
        raise ValueError(f"Empty path for {label}")
    if raw_in != raw_in.rstrip(" "):
        raise ValueError(f"Trailing whitespace in path rejected for {label}: {raw_in!r}")
    s = raw_in.strip()
    if "\x00" in s:
        raise ValueError(f"NUL byte in path for {label}")
    if s.startswith("\\\\") or s.startswith("//"):
        raise ValueError(f"UNC or Windows device path rejected for {label}: {s!r}")
    if s.startswith("\\?\\") or s.startswith("\\.\\"):
        raise ValueError(f"Windows device path rejected for {label}: {s!r}")
    parts = [p for p in re.split(r"[\\/]+", s) if p]
    for idx_p, p in enumerate(parts):
        if p == "..":
            raise ValueError(f"Path traversal component '..' rejected for {label}: {s!r}")
        if idx_p == 0 and len(p) == 2 and p[1] == ":" and p[0].isalpha():
            continue
        if p.endswith(".") or p.endswith(" "):
            raise ValueError(f"Trailing dot/space path component rejected for {label}: {p!r}")
        stem_upper = p.split(".", 1)[0].upper()
        if stem_upper in _WINDOWS_RESERVED_DEVICE_NAMES:
            raise ValueError(f"Windows reserved device name rejected for {label}: {p!r}")
    return s


def _is_symlink_or_reparse_point(path: Path) -> bool:
    """
    Cross-platform detection of symbolic links, Windows directory junctions (`Path.is_junction()`),
    and Windows reparse points (`FILE_ATTRIBUTE_REPARSE_POINT`).
    """
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if hasattr(path, "is_junction"):
        try:
            if path.is_junction():
                return True
        except OSError:
            return True
    try:
        st = os.lstat(str(path))
        if stat.S_ISLNK(st.st_mode):
            return True
        file_attrs = getattr(st, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        if file_attrs and (file_attrs & reparse_flag):
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _validate_prior_sqlite_snapshot(
    prior_sqlite: Any,
    capture_id: str,
    *,
    require_complete: bool = True,
    allow_insert_empty: bool = False,
) -> Dict[str, Any]:
    if prior_sqlite is None:
        if require_complete:
            raise ValueError("Journal 'prior_sqlite' snapshot is required and cannot be None.")
        return {}
    if not isinstance(prior_sqlite, dict):
        raise ValueError("Journal 'prior_sqlite' must be a dict.")
    unknown_top = set(prior_sqlite.keys()) - ALLOWED_PRIOR_SQLITE_KEYS
    if unknown_top:
        raise ValueError(f"Unknown keys in prior_sqlite: {sorted(unknown_top)!r}")
    if require_complete:
        missing_top = ALLOWED_PRIOR_SQLITE_KEYS - set(prior_sqlite.keys())
        if missing_top:
            raise ValueError(f"Incomplete prior_sqlite snapshot; missing keys: {sorted(missing_top)!r}")

    def _validate_row(row: Any, allowed_cols: frozenset, table_name: str) -> Dict[str, Any]:
        if not isinstance(row, dict) or not row:
            raise ValueError(f"prior_sqlite.{table_name} must be a non-empty dict.")
        clean_row: Dict[str, Any] = {}
        for k, v in row.items():
            if not isinstance(k, str) or k not in allowed_cols:
                raise ValueError(f"Disallowed column {k!r} in prior_sqlite.{table_name}")
            if v is not None and not isinstance(v, (str, int, float, bool)):
                raise ValueError(f"Unsupported value type {type(v).__name__} for {table_name}.{k}")
            clean_row[k] = v
        if str(clean_row.get("capture_id", "")) != capture_id:
            raise ValueError(
                f"prior_sqlite.{table_name}.capture_id={clean_row.get('capture_id')!r} != journal capture_id={capture_id!r}"
            )
        return clean_row

    clean_sql: Dict[str, Any] = {}
    if "revision_seq" in prior_sqlite:
        rseq = prior_sqlite["revision_seq"]
        if rseq is None:
            if require_complete:
                raise ValueError("prior_sqlite.revision_seq cannot be None.")
        elif isinstance(rseq, bool) or not isinstance(rseq, int) or rseq < (0 if (allow_insert_empty or not require_complete) else 1):
            raise ValueError(f"Invalid prior_sqlite.revision_seq: {rseq!r}")
        clean_sql["revision_seq"] = rseq

    if "captures_row" in prior_sqlite:
        cr = prior_sqlite["captures_row"]
        if cr is None:
            if require_complete and not allow_insert_empty:
                raise ValueError("prior_sqlite.captures_row cannot be None.")
            clean_sql["captures_row"] = None
        else:
            clean_sql["captures_row"] = _validate_row(cr, ALLOWED_CAPTURES_COLS, "captures")

    if "capture_projects_row" in prior_sqlite:
        cpr = prior_sqlite["capture_projects_row"]
        clean_sql["capture_projects_row"] = (
            _validate_row(cpr, ALLOWED_CAPTURE_PROJECTS_COLS, "capture_projects") if cpr is not None else None
        )

    if "capture_variants_rows" in prior_sqlite:
        cvrs = prior_sqlite["capture_variants_rows"]
        if cvrs is None:
            if require_complete:
                raise ValueError("prior_sqlite.capture_variants_rows must be a list, not None.")
            clean_sql["capture_variants_rows"] = None
        else:
            if not isinstance(cvrs, list):
                raise ValueError("prior_sqlite.capture_variants_rows must be a list.")
            clean_sql["capture_variants_rows"] = [
                _validate_row(vr, ALLOWED_CAPTURE_VARIANTS_COLS, "capture_variants") for vr in cvrs
            ]

    return clean_sql


@dataclass
class ProjectUpdateTransactionJournal:
    """
    Durable write-ahead and rollback journal for multi-file + SQLite project state updates
    (`exr`, `preview`, `thumbnail`, `manifest`, and SQLite `captures` / `capture_projects` / `capture_variants`).
    """
    tx_id: str
    capture_id: str
    schema_version: int = PROJECT_UPDATE_TX_SCHEMA_VERSION
    phase: str = "prepared"  # "prepared", "applying", "sqlite_committed", "completed", "rolled_back", "rollback_failed"
    target_revision: int = 1
    prior_revision: int = 1
    prior_revision_seq: int = 1
    prior_files: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    staged_files: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    prior_sqlite: Dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    last_error: str = ""
    journal_file_path: Optional[Path] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "tx_id": str(self.tx_id),
            "capture_id": str(self.capture_id),
            "phase": str(self.phase),
            "target_revision": int(self.target_revision),
            "prior_revision": int(self.prior_revision),
            "prior_revision_seq": int(self.prior_revision_seq),
            "prior_files": dict(self.prior_files or {}),
            "staged_files": dict(self.staged_files or {}),
            "prior_sqlite": dict(self.prior_sqlite or {}),
            "created_at": str(self.created_at),
            "updated_at": str(self.updated_at),
            "last_error": str(self.last_error),
        }

    def compute_plan_sha256(self) -> str:
        """
        Computes a deterministic SHA-256 digest over the immutable transaction plan fields
        (excluding mutable `phase`, timestamps, and `last_error`), bound to SQLite before any live replacement.
        """
        canonical = {
            "schema_version": int(self.schema_version),
            "tx_id": str(self.tx_id),
            "capture_id": str(self.capture_id),
            "prior_revision": int(self.prior_revision),
            "target_revision": int(self.target_revision),
            "prior_revision_seq": int(self.prior_revision_seq),
            "prior_files": dict(self.prior_files or {}),
            "staged_files": dict(self.staged_files or {}),
            "prior_sqlite": dict(self.prior_sqlite or {}),
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    @classmethod
    def from_dict(
        cls,
        data: Dict[str, Any],
        *,
        journal_file_path: Optional[Path] = None,
    ) -> "ProjectUpdateTransactionJournal":
        if not isinstance(data, dict):
            raise ValueError("Project transaction journal must be a JSON object.")
        raw_sv = data.get("schema_version", PROJECT_UPDATE_TX_SCHEMA_VERSION)
        if isinstance(raw_sv, bool) or not isinstance(raw_sv, int) or raw_sv < 1 or raw_sv > PROJECT_UPDATE_TX_SCHEMA_VERSION:
            raise ValueError(f"Unsupported project transaction journal schema_version: {raw_sv!r}")
        tx_id = str(data.get("tx_id", "")).strip()
        cid = str(data.get("capture_id", "")).strip()
        if (
            not tx_id
            or not cid
            or tx_id in (".", "..")
            or cid in (".", "..")
            or not _PROJECT_TX_SAFE_ID_RE.fullmatch(tx_id)
            or not _PROJECT_TX_SAFE_ID_RE.fullmatch(cid)
        ):
            raise ValueError("Project transaction journal requires valid safe 'tx_id' and 'capture_id'.")
        phase_str = str(data.get("phase", "applying") or "applying").strip()
        if phase_str not in VALID_PROJECT_TX_PHASES:
            raise ValueError(f"Invalid project transaction journal phase: {phase_str!r}")
        raw_t_rev = data.get("target_revision")
        raw_p_rev = data.get("prior_revision")
        raw_p_seq = data.get("prior_revision_seq")
        if isinstance(raw_t_rev, bool) or not isinstance(raw_t_rev, int) or raw_t_rev < 1:
            raise ValueError(f"Invalid target_revision in journal: {raw_t_rev!r}")
        if isinstance(raw_p_rev, bool) or not isinstance(raw_p_rev, int) or raw_p_rev < 0:
            raise ValueError(f"Invalid prior_revision in journal: {raw_p_rev!r}")
        if raw_t_rev <= raw_p_rev:
            raise ValueError(f"Journal target_revision ({raw_t_rev}) must be > prior_revision ({raw_p_rev}).")
        if isinstance(raw_p_seq, bool) or not isinstance(raw_p_seq, int) or raw_p_seq < 1:
            raise ValueError(f"Invalid prior_revision_seq in journal: {raw_p_seq!r}")

        raw_pf = data.get("prior_files")
        if not isinstance(raw_pf, dict) or not raw_pf:
            raise ValueError("Journal 'prior_files' must be a non-empty dict.")
        clean_pf: Dict[str, Dict[str, Any]] = {}
        for role, f_info in raw_pf.items():
            role_s = str(role)
            if role_s not in ALLOWED_PROJECT_TX_ROLES:
                raise ValueError(f"Disallowed role in prior_files: {role_s!r}")
            if not isinstance(f_info, dict):
                raise ValueError(f"Journal prior_files[{role_s!r}] must be a dict.")
            p_s = _validate_raw_tx_path_string(str(f_info.get("path", "") or ""), f"prior_files[{role_s!r}].path")
            raw_existed = f_info.get("existed")
            if not isinstance(raw_existed, bool):
                raise ValueError(f"Journal prior_files[{role_s!r}].existed must be a JSON boolean, got {type(raw_existed).__name__}")
            existed = raw_existed
            raw_bak = f_info.get("backup_path", "")
            if not isinstance(raw_bak, str):
                raise ValueError(f"Journal prior_files[{role_s!r}].backup_path must be a string.")
            bak_raw = raw_bak.strip()
            raw_sha = f_info.get("sha256", "")
            if not isinstance(raw_sha, str):
                raise ValueError(f"Journal prior_files[{role_s!r}].sha256 must be a string.")
            sha_s = raw_sha.strip().lower()
            raw_sz = f_info.get("size")
            if isinstance(raw_sz, bool) or not isinstance(raw_sz, int):
                raise ValueError(f"Journal prior_files[{role_s!r}].size must be an integer, got {raw_sz!r}")
            sz_v = raw_sz
            if existed:
                if not bak_raw:
                    raise ValueError(f"prior_files[{role_s!r}] with existed=True requires non-empty backup_path.")
                bak_s = _validate_raw_tx_path_string(bak_raw, f"prior_files[{role_s!r}].backup_path")
                if len(sha_s) != 64 or any(c not in "0123456789abcdef" for c in sha_s) or sz_v < 0:
                    raise ValueError(f"Invalid sha256/size in prior_files[{role_s!r}]")
            else:
                if bak_raw or sha_s or sz_v != 0:
                    raise ValueError(
                        f"prior_files[{role_s!r}] with existed=False must have empty backup_path, empty sha256, and size=0."
                    )
                bak_s = ""
            clean_pf[role_s] = {
                "path": p_s,
                "existed": existed,
                "sha256": sha_s,
                "size": sz_v,
                "backup_path": bak_s,
            }

        raw_sf = data.get("staged_files")
        if not isinstance(raw_sf, dict) or not raw_sf:
            raise ValueError("Journal 'staged_files' must be a non-empty dict.")
        clean_sf: Dict[str, Dict[str, Any]] = {}
        for role, s_info in raw_sf.items():
            role_s = str(role)
            if role_s not in ALLOWED_PROJECT_TX_ROLES:
                raise ValueError(f"Disallowed role in staged_files: {role_s!r}")
            if not isinstance(s_info, dict):
                raise ValueError(f"Journal staged_files[{role_s!r}] must be a dict.")
            fp_s = _validate_raw_tx_path_string(str(s_info.get("final_path", "") or ""), f"staged_files[{role_s!r}].final_path")
            raw_sp = s_info.get("staged_path", "")
            if not isinstance(raw_sp, str) or not raw_sp.strip():
                raise ValueError(f"staged_files[{role_s!r}].staged_path must be a non-empty string.")
            sp_s = _validate_raw_tx_path_string(raw_sp.strip(), f"staged_files[{role_s!r}].staged_path")
            raw_sha = s_info.get("sha256", "")
            if not isinstance(raw_sha, str):
                raise ValueError(f"staged_files[{role_s!r}].sha256 must be a string.")
            sha_s = raw_sha.strip().lower()
            raw_sz = s_info.get("size")
            if isinstance(raw_sz, bool) or not isinstance(raw_sz, int):
                raise ValueError(f"staged_files[{role_s!r}].size must be an integer, got {raw_sz!r}")
            sz_v = raw_sz
            if len(sha_s) != 64 or any(c not in "0123456789abcdef" for c in sha_s) or sz_v <= 0:
                raise ValueError(f"Invalid sha256/size in staged_files[{role_s!r}]")
            clean_sf[role_s] = {
                "staged_path": sp_s,
                "final_path": fp_s,
                "sha256": sha_s,
                "size": sz_v,
            }

        if set(clean_pf.keys()) != set(clean_sf.keys()):
            raise ValueError(
                f"Journal role set mismatch: prior_files={sorted(clean_pf.keys())} != staged_files={sorted(clean_sf.keys())}"
            )

        raw_sql = _validate_prior_sqlite_snapshot(
            data.get("prior_sqlite"),
            cid,
            require_complete=True,
            allow_insert_empty=(int(raw_p_rev) == 0),
        )

        return cls(
            tx_id=tx_id,
            capture_id=cid,
            schema_version=int(raw_sv),
            phase=phase_str,
            target_revision=int(raw_t_rev),
            prior_revision=int(raw_p_rev),
            prior_revision_seq=int(raw_p_seq),
            prior_files=clean_pf,
            staged_files=clean_sf,
            prior_sqlite=dict(raw_sql or {}),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            last_error=str(data.get("last_error", "")),
            journal_file_path=journal_file_path,
        )
VALID_HISTORY_MODES: Tuple[str, ...] = ("off", "saved_or_copied", "all_completed")
VALID_BATCH_CONFLICT_POLICIES: Tuple[str, ...] = ("skip", "rename", "overwrite")
VALID_HISTORY_SORT_MODES: Tuple[str, ...] = (
    "newest",
    "oldest",
    "largest",
    "smallest",
    "favorites_first",
)
VALID_HISTORY_VIEW_MODES: Tuple[str, ...] = ("grid", "list")
HISTORY_VIEW_MODES: Tuple[str, ...] = VALID_HISTORY_VIEW_MODES
HISTORY_CATEGORY_FILTERS: Tuple[str, ...] = ("all", "favorites", "recent", "with_text")

HISTORY_AQUA_THEMES: Dict[str, Dict[str, Any]] = {
    "ocean_current": {
        "label": "Aqua Classic",
        "primary_rgb": (0, 145, 225),
        "mid_rgb": (0, 210, 245),
        "accent_rgb": (65, 255, 195),
        "dialog_top_rgb": (10, 62, 118),
        "dialog_mid_rgb": (6, 108, 174),
        "dialog_bot_rgb": (4, 48, 92),
        "border_rgb": (95, 235, 255),
        "border_inner_rgb": (0, 230, 255),
        "card_bg_rgb": (7, 34, 68),
        "card_sel_rgb": (12, 88, 156),
        "text_accent_hex": "#8CF4FF",
    },
    "emerald_lagoon": {
        "label": "Emerald Glass",
        "primary_rgb": (0, 158, 148),
        "mid_rgb": (18, 222, 188),
        "accent_rgb": (110, 255, 165),
        "dialog_top_rgb": (8, 72, 78),
        "dialog_mid_rgb": (10, 122, 118),
        "dialog_bot_rgb": (4, 52, 58),
        "border_rgb": (110, 250, 215),
        "border_inner_rgb": (32, 242, 195),
        "card_bg_rgb": (6, 42, 48),
        "card_sel_rgb": (12, 104, 102),
        "text_accent_hex": "#98FFE0",
    },
    "aurora_mint": {
        "label": "Deep Ocean",
        "primary_rgb": (14, 138, 195),
        "mid_rgb": (42, 228, 212),
        "accent_rgb": (135, 255, 210),
        "dialog_top_rgb": (10, 66, 98),
        "dialog_mid_rgb": (14, 118, 148),
        "dialog_bot_rgb": (5, 48, 76),
        "border_rgb": (125, 252, 235),
        "border_inner_rgb": (64, 245, 220),
        "card_bg_rgb": (7, 38, 60),
        "card_sel_rgb": (14, 96, 132),
        "text_accent_hex": "#9EFFEC",
    },
    "sapphire_zenith": {
        "label": "Sunset Gel",
        "primary_rgb": (18, 108, 230),
        "mid_rgb": (55, 178, 255),
        "accent_rgb": (110, 235, 255),
        "dialog_top_rgb": (12, 48, 118),
        "dialog_mid_rgb": (18, 86, 178),
        "dialog_bot_rgb": (6, 34, 88),
        "border_rgb": (120, 215, 255),
        "border_inner_rgb": (65, 195, 255),
        "card_bg_rgb": (8, 30, 74),
        "card_sel_rgb": (18, 76, 164),
        "text_accent_hex": "#9EDBFF",
    },
    "crystal_frost": {
        "label": "Midnight Slate",
        "primary_rgb": (52, 138, 196),
        "mid_rgb": (118, 208, 248),
        "accent_rgb": (195, 248, 255),
        "dialog_top_rgb": (20, 58, 92),
        "dialog_mid_rgb": (36, 96, 144),
        "dialog_bot_rgb": (12, 38, 66),
        "border_rgb": (175, 242, 255),
        "border_inner_rgb": (135, 228, 255),
        "card_bg_rgb": (14, 34, 56),
        "card_sel_rgb": (32, 82, 128),
        "text_accent_hex": "#C4F4FF",
    },
}

_THEME_ALIASES: Dict[str, str] = {
    "aqua classic": "ocean_current",
    "bondi blue": "ocean_current",
    "deep sea": "aurora_mint",
    "ocean current": "ocean_current",
    "ocean_current": "ocean_current",
    "emerald glass": "emerald_lagoon",
    "emerald lagoon": "emerald_lagoon",
    "emerald_lagoon": "emerald_lagoon",
    "deep ocean": "aurora_mint",
    "aurora mint": "aurora_mint",
    "aurora_mint": "aurora_mint",
    "sunset gel": "sapphire_zenith",
    "sapphire zenith": "sapphire_zenith",
    "sapphire_zenith": "sapphire_zenith",
    "midnight slate": "crystal_frost",
    "crystal frost": "crystal_frost",
    "crystal_frost": "crystal_frost",
}


def normalize_history_aqua_theme(theme_name: str) -> str:
    raw = str(theme_name or "ocean_current").strip().lower()
    if raw in HISTORY_AQUA_THEMES:
        return raw
    if raw in _THEME_ALIASES:
        return _THEME_ALIASES[raw]
    for k, spec in HISTORY_AQUA_THEMES.items():
        if str(spec.get("label", "")).strip().lower() == raw:
            return k
    return "ocean_current"


def get_history_aqua_theme_spec(theme_name: str) -> Dict[str, Any]:
    return HISTORY_AQUA_THEMES[normalize_history_aqua_theme(theme_name)]


def get_default_history_root() -> Path:
    """Return `%LOCALAPPDATA%\\Prismwake\\History` on Windows or `~/.local/share/Prismwake/History` elsewhere."""
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "Prismwake" / "History"
        return Path.home() / "AppData" / "Local" / "Prismwake" / "History"
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return Path(xdg_data) / "Prismwake" / "History"
    return Path.home() / ".local" / "share" / "Prismwake" / "History"


@dataclass
class HistoryVariantInfo:
    """Normalized file export variant linked to a single logical `HistoryEntry`."""
    variant_id: int = 0
    capture_id: str = ""
    variant_role: str = "sdr_png"
    format_code: str = "png"
    file_path: str = ""
    file_size_bytes: int = 0
    width: int = 0
    height: int = 0
    is_managed: bool = True
    preset_id: str = ""
    tone_map_params_json: str = "{}"
    created_at: str = ""
    annotations_json: str = "[]"
    annotation_white_nits: float = 203.0

    @property
    def exists(self) -> bool:
        try:
            return bool(self.file_path and Path(self.file_path).is_file())
        except Exception:
            return False

    @property
    def tone_map_params(self) -> Any:
        from hdrstudio.document import ToneMapParameters
        try:
            d = json.loads(self.tone_map_params_json or "{}")
            if isinstance(d, dict) and d:
                return ToneMapParameters.from_dict(d)
        except Exception:
            pass
        return ToneMapParameters()

    @property
    def annotations_snapshot(self) -> List[Dict[str, Any]]:
        try:
            raw = json.loads(self.annotations_json or "[]")
            if isinstance(raw, list):
                return [_serialize_annotation_item(a) for a in raw]
        except Exception:
            pass
        return []

    def to_dict(self) -> Dict[str, Any]:
        return {
            "variant_id": int(self.variant_id),
            "capture_id": str(self.capture_id),
            "variant_role": str(self.variant_role),
            "format_code": str(self.format_code),
            "file_path": str(self.file_path),
            "file_size_bytes": int(self.file_size_bytes),
            "width": int(self.width),
            "height": int(self.height),
            "is_managed": bool(self.is_managed),
            "preset_id": str(self.preset_id),
            "tone_map_params_json": str(self.tone_map_params_json),
            "annotations_json": str(self.annotations_json),
            "annotations_snapshot": self.annotations_snapshot,
            "annotation_white_nits": float(self.annotation_white_nits),
            "created_at": str(self.created_at),
            "exists": self.exists,
        }


@dataclass
class HdrHistoryProjectManifest:
    """Versioned JSON project manifest for non-destructive HDR Studio reopening from History."""
    schema_version: int = HDR_PROJECT_MANIFEST_SCHEMA_VERSION
    capture_id: str = ""
    hdr_capture_uid: str = ""
    created_at: str = ""
    updated_at: str = ""
    hdr_source_relpath: str = ""
    hdr_source_path: str = ""
    crop_metadata: Dict[str, Any] = field(default_factory=dict)
    tone_map_params: Dict[str, Any] = field(default_factory=dict)
    annotation_reference_white_nits: float = 203.0
    annotations_snapshot: List[Dict[str, Any]] = field(default_factory=list)
    variants: List[Dict[str, Any]] = field(default_factory=list)
    project_revision: int = 1
    monitor_profile_snapshot: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "capture_id": str(self.capture_id),
            "hdr_capture_uid": str(self.hdr_capture_uid),
            "created_at": str(self.created_at),
            "updated_at": str(self.updated_at),
            "hdr_source_relpath": str(self.hdr_source_relpath),
            "hdr_source_path": str(self.hdr_source_path),
            "crop_metadata": dict(self.crop_metadata or {}),
            "tone_map_params": dict(self.tone_map_params or {}),
            "annotation_reference_white_nits": float(self.annotation_reference_white_nits),
            "annotations_snapshot": list(self.annotations_snapshot or []),
            "variants": list(self.variants or []),
            "project_revision": max(1, int(self.project_revision or 1)),
            "monitor_profile_snapshot": dict(self.monitor_profile_snapshot or {}),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    def deserialize_annotations(self, *, strict: bool = False) -> List[Any]:
        return [_deserialize_annotation_item(a, strict=strict) for a in (self.annotations_snapshot or [])]

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HdrHistoryProjectManifest":
        raw_anns = list(data.get("annotations_snapshot") or [])
        norm_anns: List[Dict[str, Any]] = []
        for raw_a in raw_anns:
            try:
                norm_anns.append(_serialize_annotation_item(_deserialize_annotation_item(raw_a, strict=False)))
            except Exception:
                if isinstance(raw_a, dict):
                    clean_a = dict(raw_a)
                    clean_a["mask"] = None
                    clean_a["compressed_mask"] = {"__prismwake_bytes__": "base64_v1", "b64": "", "byte_len": 0}
                    norm_anns.append(_serialize_annotation_item(clean_a))
        return cls(
            schema_version=int(data.get("schema_version", HDR_PROJECT_MANIFEST_SCHEMA_VERSION)),
            capture_id=str(data.get("capture_id", "")),
            hdr_capture_uid=str(data.get("hdr_capture_uid", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            hdr_source_relpath=str(data.get("hdr_source_relpath", "")),
            hdr_source_path=str(data.get("hdr_source_path", "")),
            crop_metadata=dict(data.get("crop_metadata") or {}),
            tone_map_params=dict(data.get("tone_map_params") or {}),
            annotation_reference_white_nits=float(data.get("annotation_reference_white_nits", 203.0)),
            annotations_snapshot=norm_anns,
            variants=list(data.get("variants") or []),
            project_revision=max(1, int(data.get("project_revision", 1) or 1)),
            monitor_profile_snapshot=dict(data.get("monitor_profile_snapshot") or {}),
        )

    @classmethod
    def from_json(cls, raw_json: str) -> "HdrHistoryProjectManifest":
        return cls.from_dict(json.loads(raw_json))


@dataclass
class PendingHistoryExportReceipt:
    """
    Retryable receipt for an already-committed HDR Studio / Overlay export whose History SQLite
    or manifest update encountered a transient error. Carries monotonic `base_project_revision`
    and `state_revision` tokens so `reconcile_pending_exports()` never rolls back newer project
    edits when linking already-saved PNG/EXR/JXR files into History.
    """
    receipt_key: str
    schema_version: int = PENDING_EXPORT_RECEIPT_SCHEMA_VERSION
    capture_id: str = ""
    hdr_capture_uid: str = ""
    workflow_origin: str = "reopen_studio"
    export_format: str = "dual_png_exr"
    shared_basename: str = ""
    sdr_png_path: str = ""
    hdr_exr_path: str = ""
    hdr_jxr_path: str = ""
    frozen_tone_map_params: Dict[str, Any] = field(default_factory=dict)
    frozen_annotations_snapshot: List[Dict[str, Any]] = field(default_factory=list)
    frozen_annotation_white_nits: float = 203.0
    live_tone_map_params: Optional[Dict[str, Any]] = None
    live_annotations_snapshot: Optional[List[Dict[str, Any]]] = None
    live_annotation_white_nits: Optional[float] = None
    base_project_revision: int = 0
    state_revision: int = 0
    capture_mode: str = "region"
    last_error: str = ""
    attempts: int = 1
    status: str = "retry_pending"
    file_sha256_map: Dict[str, str] = field(default_factory=dict)
    file_size_map: Dict[str, int] = field(default_factory=dict)
    created_at: str = ""
    crop_metadata: Dict[str, Any] = field(default_factory=dict)
    receipt_generation: int = 1
    payload_sha256: str = ""
    receipt_file_path: Optional[Path] = None
    durable_on_disk: bool = False
    retry_callable: Optional[Callable[[], bool]] = field(default=None, repr=False)

    def compute_payload_sha256(self) -> str:
        canonical = {
            "schema_version": int(self.schema_version),
            "receipt_key": str(self.receipt_key),
            "capture_id": str(self.capture_id),
            "hdr_capture_uid": str(self.hdr_capture_uid),
            "workflow_origin": str(self.workflow_origin),
            "export_format": str(self.export_format),
            "shared_basename": str(self.shared_basename),
            "sdr_png_path": str(self.sdr_png_path),
            "hdr_exr_path": str(self.hdr_exr_path),
            "hdr_jxr_path": str(self.hdr_jxr_path),
            "frozen_tone_map_params": dict(self.frozen_tone_map_params or {}),
            "frozen_annotations_snapshot": [_serialize_annotation_item(a) for a in (self.frozen_annotations_snapshot or [])],
            "frozen_annotation_white_nits": float(self.frozen_annotation_white_nits),
            "live_tone_map_params": dict(self.live_tone_map_params) if isinstance(self.live_tone_map_params, dict) else None,
            "live_annotations_snapshot": [_serialize_annotation_item(a) for a in self.live_annotations_snapshot] if isinstance(self.live_annotations_snapshot, list) else None,
            "live_annotation_white_nits": float(self.live_annotation_white_nits) if self.live_annotation_white_nits is not None else None,
            "base_project_revision": int(self.base_project_revision),
            "state_revision": int(self.state_revision),
            "capture_mode": str(self.capture_mode),
            "crop_metadata": dict(self.crop_metadata or {}),
            "status": str(self.status or "retry_pending"),
            "receipt_generation": max(1, int(self.receipt_generation or 1)),
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        eff_sha = str(self.payload_sha256 or "").strip() or self.compute_payload_sha256()
        return {
            "schema_version": int(self.schema_version),
            "receipt_key": str(self.receipt_key),
            "capture_id": str(self.capture_id),
            "hdr_capture_uid": str(self.hdr_capture_uid),
            "workflow_origin": str(self.workflow_origin),
            "export_format": str(self.export_format),
            "shared_basename": str(self.shared_basename),
            "sdr_png_path": str(self.sdr_png_path),
            "hdr_exr_path": str(self.hdr_exr_path),
            "hdr_jxr_path": str(self.hdr_jxr_path),
            "frozen_tone_map_params": dict(self.frozen_tone_map_params or {}),
            "frozen_annotations_snapshot": [_serialize_annotation_item(a) for a in (self.frozen_annotations_snapshot or [])],
            "frozen_annotation_white_nits": float(self.frozen_annotation_white_nits),
            "live_tone_map_params": dict(self.live_tone_map_params) if isinstance(self.live_tone_map_params, dict) else None,
            "live_annotations_snapshot": [_serialize_annotation_item(a) for a in self.live_annotations_snapshot] if isinstance(self.live_annotations_snapshot, list) else None,
            "live_annotation_white_nits": float(self.live_annotation_white_nits) if self.live_annotation_white_nits is not None else None,
            "base_project_revision": int(self.base_project_revision),
            "state_revision": int(self.state_revision),
            "capture_mode": str(self.capture_mode),
            "crop_metadata": dict(self.crop_metadata or {}),
            "last_error": str(self.last_error),
            "attempts": int(self.attempts),
            "status": str(self.status or "retry_pending"),
            "receipt_generation": max(1, int(self.receipt_generation or 1)),
            "payload_sha256": eff_sha,
            "file_sha256_map": {str(k): str(v) for k, v in (self.file_sha256_map or {}).items() if v},
            "file_size_map": {str(k): int(v) for k, v in (self.file_size_map or {}).items() if int(v or 0) > 0},
            "created_at": str(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], *, receipt_file_path: Optional[Path] = None) -> "PendingHistoryExportReceipt":
        if not isinstance(data, dict):
            raise ValueError("Pending export receipt data must be a JSON object.")
        if "schema_version" not in data or data.get("schema_version") is None:
            eff_schema_ver = PENDING_EXPORT_RECEIPT_SCHEMA_VERSION
        else:
            raw_sv = data.get("schema_version")
            if isinstance(raw_sv, bool) or not isinstance(raw_sv, int):
                raise ValueError(f"Invalid pending export receipt schema_version type: {raw_sv!r}")
            if raw_sv < 1 or raw_sv > PENDING_EXPORT_RECEIPT_SCHEMA_VERSION:
                raise ValueError(
                    f"Unsupported pending export receipt schema_version={raw_sv} "
                    f"(supported: 1..{PENDING_EXPORT_RECEIPT_SCHEMA_VERSION})"
                )
            eff_schema_ver = int(raw_sv)

        rkey = str(data.get("receipt_key", "")).strip()
        if not rkey:
            raise ValueError("Pending export receipt is missing required 'receipt_key'.")

        raw_sha = data.get("file_sha256_map")
        raw_sz = data.get("file_size_map")
        raw_fanns = list(data.get("frozen_annotations_snapshot") or [])
        norm_fanns = [_serialize_annotation_item(_deserialize_annotation_item(a, strict=False)) for a in raw_fanns]
        raw_lanns = data.get("live_annotations_snapshot")
        norm_lanns = (
            [_serialize_annotation_item(_deserialize_annotation_item(a, strict=False)) for a in raw_lanns]
            if isinstance(raw_lanns, list)
            else None
        )
        is_on_disk = bool(
            receipt_file_path is not None
            and Path(receipt_file_path).is_file()
            and Path(receipt_file_path).stat().st_size > 0
        )
        obj = cls(
            receipt_key=rkey,
            schema_version=eff_schema_ver,
            capture_id=str(data.get("capture_id", "")),
            hdr_capture_uid=str(data.get("hdr_capture_uid", "")),
            workflow_origin=str(data.get("workflow_origin", "reopen_studio")),
            export_format=str(data.get("export_format", "dual_png_exr")),
            shared_basename=str(data.get("shared_basename", "")),
            sdr_png_path=str(data.get("sdr_png_path", "")),
            hdr_exr_path=str(data.get("hdr_exr_path", "")),
            hdr_jxr_path=str(data.get("hdr_jxr_path", "")),
            frozen_tone_map_params=dict(data.get("frozen_tone_map_params") or {}),
            frozen_annotations_snapshot=norm_fanns,
            frozen_annotation_white_nits=float(data.get("frozen_annotation_white_nits", 203.0)),
            live_tone_map_params=dict(data["live_tone_map_params"]) if isinstance(data.get("live_tone_map_params"), dict) else None,
            live_annotations_snapshot=norm_lanns,
            live_annotation_white_nits=float(data["live_annotation_white_nits"]) if data.get("live_annotation_white_nits") is not None else None,
            base_project_revision=int(data.get("base_project_revision", 0) or 0),
            state_revision=int(data.get("state_revision", 0) or 0),
            capture_mode=str(data.get("capture_mode", "region")),
            last_error=str(data.get("last_error", "")),
            attempts=int(data.get("attempts", 1)),
            status=str(data.get("status", "retry_pending") or "retry_pending"),
            file_sha256_map={str(k): str(v) for k, v in raw_sha.items()} if isinstance(raw_sha, dict) else {},
            file_size_map={str(k): int(v) for k, v in raw_sz.items()} if isinstance(raw_sz, dict) else {},
            created_at=str(data.get("created_at", "")),
            crop_metadata=dict(data.get("crop_metadata") or {}) if isinstance(data.get("crop_metadata"), dict) else {},
            receipt_generation=max(1, int(data.get("receipt_generation", 1) or 1)),
            payload_sha256=str(data.get("payload_sha256", "") or ""),
            receipt_file_path=receipt_file_path,
            durable_on_disk=is_on_disk,
        )
        if not obj.payload_sha256:
            obj.payload_sha256 = obj.compute_payload_sha256()
        return obj


@dataclass
class PendingExportReconciliationReport:
    """Observable outcome of a pending-export receipt reconciliation pass."""
    discovered_count: int = 0
    reconciled_count: int = 0
    already_committed_count: int = 0
    unresolved_count: int = 0
    invalid_or_orphaned_count: int = 0
    skipped_deleted_count: int = 0
    reconciled_keys: List[str] = field(default_factory=list)
    unresolved_keys: List[str] = field(default_factory=list)
    invalid_keys: List[str] = field(default_factory=list)
    quarantined_paths: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    elapsed_ms: float = 0.0


@dataclass
class BatchReExportItemResult:
    """Per-item outcome from a cancellable History Batch Re-Export job."""
    capture_id: str
    title: str
    status: str  # "exported", "skipped_no_hdr_source", "skipped_conflict", "cancelled", "failed"
    output_paths: Tuple[Path, ...] = ()
    primary_path: Optional[Path] = None
    error_message: str = ""
    used_hdr_source: bool = False
    elapsed_ms: float = 0.0
    allocated_item_bytes: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "exported"


@dataclass
class BatchReExportSummary:
    """Aggregate summary for a History Batch Re-Export run."""
    total_requested: int
    exported_count: int
    skipped_no_hdr_source_count: int
    skipped_conflict_count: int
    cancelled_count: int
    failed_count: int
    results: List[BatchReExportItemResult] = field(default_factory=list)
    cancelled: bool = False
    total_elapsed_ms: float = 0.0
    peak_item_bytes: int = 0


@dataclass
class HistoryEntry:
    """Single logical screenshot history record stored in SQLite (linking SDR, HDR, and Project variants)."""
    capture_id: str
    timestamp_utc: float
    date_iso: str
    image_path: str
    thumbnail_path: str
    external_save_path: str = ""
    width: int = 0
    height: int = 0
    file_size_bytes: int = 0
    favorite: bool = False
    title: str = ""
    ocr_available: bool = False
    ocr_text: str = ""
    capture_mode: str = "region"
    schema_version: int = HISTORY_SCHEMA_VERSION
    is_hdr_capture: bool = False
    has_hdr_source: bool = False
    hdr_source_path: str = ""
    project_manifest_path: str = ""
    hdr_capture_uid: str = ""
    tone_map_mode: str = "sdr_exact_knee"
    tone_map_params_json: str = "{}"
    source_peak_nits: float = 80.0
    sdr_white_nits: float = 203.0
    monitor_id: str = ""
    color_space: str = "sRGB"
    project_revision: int = 1
    variants: List[HistoryVariantInfo] = field(default_factory=list)

    @property
    def display_title(self) -> str:
        if self.title and self.title.strip():
            return self.title.strip()
        if self.external_save_path:
            return Path(self.external_save_path).name
        if self.image_path:
            return Path(self.image_path).name
        return f"Capture {self.capture_id[:8]}"

    @property
    def image_exists(self) -> bool:
        try:
            if self.image_path and Path(self.image_path).is_file():
                return True
            if self.external_save_path and Path(self.external_save_path).is_file():
                return True
        except Exception:
            pass
        return False

    @property
    def hdr_source_exists(self) -> bool:
        try:
            return bool(self.has_hdr_source and self.hdr_source_path and Path(self.hdr_source_path).is_file())
        except Exception:
            return False

    @property
    def project_manifest_exists(self) -> bool:
        try:
            return bool(self.project_manifest_path and Path(self.project_manifest_path).is_file())
        except Exception:
            return False

    @property
    def can_reopen_in_hdr_studio(self) -> bool:
        return self.hdr_source_exists

    @property
    def has_missing_references(self) -> bool:
        if not self.image_exists:
            return True
        if self.has_hdr_source and not self.hdr_source_exists:
            return True
        for v in self.variants:
            if v.file_path and not v.exists:
                return True
        return False

    @property
    def format_badges(self) -> Tuple[str, ...]:
        badges: List[str] = []
        if self.hdr_source_exists:
            badges.append("HDR Source")
        elif self.has_hdr_source and not self.hdr_source_exists:
            badges.append("Missing Source")
        elif self.is_hdr_capture:
            badges.append("HDR (Cleaned)")

        if self.image_exists or any(v.format_code.lower() in ("png", "jpg", "jpeg") and v.exists for v in self.variants):
            badges.append("SDR")
        if any(v.format_code.lower() == "exr" and v.exists for v in self.variants) or self.hdr_source_exists:
            badges.append("EXR")
        if any(v.format_code.lower() == "jxr" and v.exists for v in self.variants):
            badges.append("JXR")
        if self.project_manifest_exists:
            badges.append("Project")
        if not self.image_exists and "Missing Source" not in badges:
            badges.append("Missing Source")
        return tuple(badges)

    @property
    def resolved_image_path(self) -> Optional[Path]:
        for cand in (self.image_path, self.external_save_path):
            if cand:
                try:
                    p = Path(cand)
                    if p.is_file():
                        return p
                except Exception:
                    continue
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "capture_id": self.capture_id,
            "timestamp_utc": float(self.timestamp_utc),
            "date_iso": self.date_iso,
            "image_path": self.image_path,
            "thumbnail_path": self.thumbnail_path,
            "external_save_path": self.external_save_path,
            "width": int(self.width),
            "height": int(self.height),
            "file_size_bytes": int(self.file_size_bytes),
            "favorite": bool(self.favorite),
            "title": self.title,
            "ocr_available": bool(self.ocr_available),
            "ocr_text": self.ocr_text,
            "capture_mode": self.capture_mode,
            "schema_version": int(self.schema_version),
            "is_hdr_capture": bool(self.is_hdr_capture),
            "has_hdr_source": bool(self.has_hdr_source),
            "hdr_source_path": self.hdr_source_path,
            "project_manifest_path": self.project_manifest_path,
            "hdr_capture_uid": self.hdr_capture_uid,
            "tone_map_mode": self.tone_map_mode,
            "tone_map_params_json": self.tone_map_params_json,
            "source_peak_nits": float(self.source_peak_nits),
            "sdr_white_nits": float(self.sdr_white_nits),
            "monitor_id": self.monitor_id,
            "color_space": self.color_space,
            "project_revision": int(self.project_revision),
            "format_badges": list(self.format_badges),
            "variants": [v.to_dict() for v in self.variants],
        }


@dataclass(frozen=True)
class HistoryStorageStats:
    total_items: int
    favorite_items: int
    ocr_indexed_items: int
    managed_images_bytes: int
    thumbnails_bytes: int
    database_bytes: int
    total_bytes: int
    root_dir: Path
    hdr_sources_bytes: int = 0
    projects_bytes: int = 0
    hdr_items_count: int = 0
    editable_project_items_count: int = 0

    @property
    def captures_bytes(self) -> int:
        return self.managed_images_bytes

    @property
    def db_bytes(self) -> int:
        return self.database_bytes

    @property
    def hdr_sources_megabytes(self) -> float:
        return self.hdr_sources_bytes / (1024.0 * 1024.0)

    @property
    def total_megabytes(self) -> float:
        return self.total_bytes / (1024.0 * 1024.0)


def _to_pil_rgb(image_source: Any) -> Image.Image:
    if isinstance(image_source, Image.Image):
        return image_source.convert("RGB")
    if isinstance(image_source, np.ndarray):
        arr = np.asarray(image_source)
        if arr.ndim == 2:
            return Image.fromarray(arr.astype(np.uint8), mode="L").convert("RGB")
        if arr.ndim == 3 and arr.shape[2] >= 3:
            return Image.fromarray(arr[:, :, :3].astype(np.uint8), mode="RGB")
        raise ValueError(f"Unsupported ndarray shape: {arr.shape}")
    if HAS_QT:
        if isinstance(image_source, QPixmap):
            image_source = image_source.toImage()
        if isinstance(image_source, QImage):
            qimg = image_source.convertToFormat(QImage.Format.Format_RGBA8888)
            w, h = qimg.width(), qimg.height()
            if w <= 0 or h <= 0:
                return Image.new("RGB", (1, 1), (0, 0, 0))
            ptr = qimg.bits()
            ptr.setsize(h * qimg.bytesPerLine())
            arr = np.frombuffer(ptr, dtype=np.uint8).reshape((h, qimg.bytesPerLine() // 4, 4))
            return Image.fromarray(arr[:, :w, :3].copy(), mode="RGB")
    raise TypeError(f"Unsupported image source type: {type(image_source)!r}")


def _atomic_save_pil_png(pil_img: Image.Image, dest_path: Path) -> int:
    """Save `pil_img` atomically via a temporary sibling file and return file size in bytes."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        prefix=f".{dest_path.stem}_",
        suffix=".tmp.png",
        dir=str(dest_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        pil_img.save(str(tmp_path), format="PNG", optimize=False)
        os.replace(str(tmp_path), str(dest_path))
        return int(dest_path.stat().st_size)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _atomic_save_pil_jpeg(
    pil_img: Image.Image,
    dest_path: Path,
    *,
    quality: int = 95,
    conflict_policy: Optional[str] = None,
    expected_original_identity: Optional[Tuple[str, int]] = None,
    expected_stub_dev_ino: Optional[Tuple[int, int]] = None,
    rename_base_stem: Optional[str] = None,
    resolved_dest_out: Optional[List[Path]] = None,
) -> int:
    """Save `pil_img` atomically as RGB JPEG via a temporary sibling file and return file size in bytes."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        prefix=f".{dest_path.stem}_",
        suffix=".tmp.jpg",
        dir=str(dest_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        with open(tmp_path, "wb") as f_jpg:
            pil_img.convert("RGB").save(f_jpg, format="JPEG", quality=max(50, min(100, int(quality))), subsampling=0)
            f_jpg.flush()
            try:
                os.fsync(f_jpg.fileno())
            except OSError as fs_exc:
                if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                    raise
        actual_dst = _batch_publish_temp_with_conflict_protection(
            tmp_path,
            dest_path,
            conflict_policy=conflict_policy,
            expected_original_identity=expected_original_identity,
            expected_stub_dev_ino=expected_stub_dev_ino,
            rename_base_stem=rename_base_stem,
        )
        if resolved_dest_out is not None:
            resolved_dest_out.append(actual_dst)
        return int(actual_dst.stat().st_size)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


_UNSUPPORTED_DIR_FSYNC_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EBADF", None) if os.name == "nt" else None,
        getattr(errno, "EACCES", None) if os.name == "nt" else None,
        getattr(errno, "EISDIR", None) if os.name == "nt" else None,
    )
    if e is not None
)


def _sync_parent_directory(dir_path: Path) -> bool:
    """
    Synchronizes `dir_path` directory entry metadata to durable storage via `os.fsync`.
    Returns `True` when directory sync succeeded, or `False` ONLY when the OS/filesystem
    explicitly reports directory descriptor `fsync` as unsupported (`os.name == 'nt'` or
    `errno` in `_UNSUPPORTED_DIR_FSYNC_ERRNOS`). Any genuine I/O error (`EIO`, `ENOSPC`,
    `EROFS`, or un-numbered `OSError`) is propagated to the caller.
    """
    if os.name == "nt":
        return False
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dfd: Optional[int] = None
    try:
        dfd = os.open(str(dir_path), flags)
        os.fsync(dfd)
        return True
    except OSError as exc:
        if exc.errno is not None and exc.errno in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
            return False
        raise
    finally:
        if dfd is not None:
            try:
                os.close(dfd)
            except OSError:
                pass


def _atomic_write_text(content: str, dest_path: Path, *, sync_parent: bool = True) -> int:
    """
    Atomically write UTF-8 text via a temporary sibling file, flushing and calling `os.fsync`
    (propagating any file-sync error), replacing `dest_path`, syncing the parent directory,
    and returning the verified byte size on disk.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        prefix=f".{dest_path.stem}_",
        suffix=".tmp",
        dir=str(dest_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if not tmp_path.is_file():
            raise OSError(f"Temporary file '{tmp_path}' missing after write/fsync.")
        os.replace(str(tmp_path), str(dest_path))
        if sync_parent:
            _sync_parent_directory(dest_path.parent)
        if not dest_path.is_file():
            raise OSError(f"Destination file '{dest_path}' missing after atomic replace.")
        return int(dest_path.stat().st_size)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


_DEFAULT_ATOMIC_SAVE_PIL_PNG = _atomic_save_pil_png
_DEFAULT_ATOMIC_WRITE_TEXT = _atomic_write_text


def _serialize_annotation_item(ann: Any) -> Dict[str, Any]:
    """
    Canonical JSON-safe serializer for an `AnnotationItem`, `_RestoredAnnotationItem`, or `dict`.
    Preserves all 18 supported annotation attributes (`tool`, `color`, `thickness`, `points`,
    `text`, `font_size`, `opacity`, `tolerance`, `callout_number`, `callout_radius`,
    `outline_color`, `blur_radius`, `pixel_size`, `shape_mode`, `fill_bbox`, `logical_bbox`,
    `compressed_mask`, `mask`) with explicit JSON-safe encodings for `bytes` and `np.ndarray`.
    """
    from hdrstudio.document import serialize_single_annotation_item
    return serialize_single_annotation_item(ann)


@dataclass
class _RestoredAnnotationItem:
    """Complete AnnotationItem representation compatible with both linear scRGB HDR and PIL/Qt SDR compositors."""
    tool: str
    color: str = "#00E5FF"
    thickness: int = 3
    points: List[Tuple[float, float]] = field(default_factory=list)
    text: str = ""
    opacity: int = 100
    tolerance: int = 32
    font_size: int = 16
    blur_radius: int = 12
    pixel_size: int = 12
    shape_mode: str = "rect"
    callout_number: int = 1
    callout_radius: int = 14
    outline_color: str = "#FFFFFF"
    fill_bbox: Optional[Tuple[int, int, int, int]] = None
    logical_bbox: Optional[Tuple[float, float, float, float]] = None
    compressed_mask: bytes = b""
    mask: Optional[np.ndarray] = None

    def effective_tool_kind(self) -> Tuple[str, str]:
        from hdrstudio.hdr_compositor import normalize_annotation_tool_and_mode
        return normalize_annotation_tool_and_mode(self)

    def decompress_mask_array(self) -> Optional[np.ndarray]:
        if not self.compressed_mask or self.fill_bbox is None:
            return None
        _, _, bw, bh = self.fill_bbox
        if bw <= 0 or bh <= 0:
            return None
        raw = zlib.decompress(self.compressed_mask)
        if len(raw) != bw * bh:
            return None
        return np.frombuffer(raw, dtype=np.uint8).reshape((bh, bw)).copy()

    def to_dict(self) -> Dict[str, Any]:
        return _serialize_annotation_item(self)


def _deserialize_annotation_item(data: Any, *, strict: bool = False) -> Any:
    """
    Deserializes a serialized annotation dictionary into `Prismwake.AnnotationItem` (when loaded)
    or `_RestoredAnnotationItem`, preserving all 18 supported fields and decoding `compressed_mask`
    (`bytes`) and `mask` (`np.ndarray`).
    """
    if not isinstance(data, dict):
        return data
    from hdrstudio.document import decode_json_safe_bytes, decode_json_safe_ndarray

    tool_str = str(data.get("tool", "pen") or "pen")
    pts = [(float(pt[0]), float(pt[1])) for pt in (data.get("points") or []) if isinstance(pt, (list, tuple)) and len(pt) >= 2]
    raw_sm = data.get("shape_mode", None)
    if raw_sm is None or str(raw_sm).strip() == "":
        shape_mode_str = "brush" if tool_str.strip().lower().endswith("_brush") else "rect"
    else:
        shape_mode_str = str(raw_sm).strip().lower()
        if tool_str.strip().lower().endswith("_brush") and shape_mode_str == "rect":
            shape_mode_str = "brush"

    raw_fb = data.get("fill_bbox", None)
    fill_bbox: Optional[Tuple[int, int, int, int]] = None
    if isinstance(raw_fb, (list, tuple)) and len(raw_fb) == 4:
        fill_bbox = (int(raw_fb[0]), int(raw_fb[1]), int(raw_fb[2]), int(raw_fb[3]))

    raw_lb = data.get("logical_bbox", None)
    logical_bbox: Optional[Tuple[float, float, float, float]] = None
    if isinstance(raw_lb, (list, tuple)) and len(raw_lb) == 4:
        logical_bbox = (float(raw_lb[0]), float(raw_lb[1]), float(raw_lb[2]), float(raw_lb[3]))

    raw_cm = data.get("compressed_mask", b"")
    try:
        comp_mask_bytes = decode_json_safe_bytes(raw_cm)
    except Exception:
        if strict:
            raise
        comp_mask_bytes = b""

    raw_mask = data.get("mask", None)
    try:
        mask_arr = decode_json_safe_ndarray(raw_mask)
    except Exception:
        if strict:
            raise
        mask_arr = None

    raw_pix = data.get("pixel_size", data.get("pixelate_size", 12))
    default_callout_no = 1 if tool_str.strip().lower() == "callout" else 0
    raw_callout_no = data.get("callout_number", default_callout_no)

    kwargs = {
        "tool": tool_str,
        "color": str(data.get("color", "#00E5FF") or "#00E5FF"),
        "thickness": int(data.get("thickness", 3) if data.get("thickness") is not None else 3),
        "points": pts,
        "text": str(data.get("text", "") if data.get("text") is not None else ""),
        "opacity": int(data.get("opacity", 100) if data.get("opacity") is not None else 100),
        "tolerance": int(data.get("tolerance", 32) if data.get("tolerance") is not None else 32),
        "font_size": int(data.get("font_size", 16) if data.get("font_size") is not None else 16),
        "blur_radius": int(data.get("blur_radius", 12) if data.get("blur_radius") is not None else 12),
        "pixel_size": int(raw_pix if raw_pix is not None else 12),
        "shape_mode": shape_mode_str,
        "callout_number": int(raw_callout_no if raw_callout_no is not None else default_callout_no),
        "callout_radius": int(data.get("callout_radius", 14) if data.get("callout_radius") is not None else 14),
        "outline_color": str(data.get("outline_color", "#FFFFFF") or "#FFFFFF"),
        "fill_bbox": fill_bbox,
        "logical_bbox": logical_bbox,
        "compressed_mask": comp_mask_bytes,
        "mask": mask_arr,
    }

    pw_mod = sys.modules.get("Prismwake")
    ann_cls = getattr(pw_mod, "AnnotationItem", None) if pw_mod is not None else None
    if ann_cls is not None:
        try:
            obj = ann_cls(**kwargs)
            return obj
        except TypeError:
            try:
                base_kwargs = {k: v for k, v in kwargs.items() if k != "mask"}
                obj = ann_cls(**base_kwargs)
                setattr(obj, "mask", mask_arr)
                return obj
            except Exception:
                pass
        except Exception:
            pass
    return _RestoredAnnotationItem(**kwargs)


class ScreenshotHistoryStore:
    """
    Persistent local SQLite + FTS5 screenshot history store (Schema v3: Linked HDR/SDR History,
    Non-Destructive HDR Studio Project Persistence, Source-Only Cleanup & Batch Re-Export).
    Handles database corruption recovery, automatic pre-migration `.bak` backup, privacy modes,
    bounded thumbnail caching, fast stats caching, and strict managed-file cleanup.
    """

    def __init__(
        self,
        root_dir: Optional[Path] = None,
        *,
        privacy_mode: str = "saved_or_copied",
        max_items: int = 500,
        max_storage_mb: int = 1024,
        max_age_days: int = 90,
        enable_ocr_indexing: bool = True,
        retain_hdr_sources: bool = True,
        thumbnail_size: Tuple[int, int] = (280, 175),
        auto_reconcile_on_startup: bool = True,
    ) -> None:
        self.root_dir: Path = Path(root_dir) if root_dir is not None else get_default_history_root()
        self.db_path: Path = self.root_dir / "history.db"
        self.images_dir: Path = self.root_dir / "images"
        self.thumbnails_dir: Path = self.root_dir / "thumbnails"
        self.hdr_sources_dir: Path = self.root_dir / "hdr_sources"
        self.projects_dir: Path = self.root_dir / "projects"
        self.pending_exports_dir: Path = self.root_dir / "pending_exports"
        self.quarantined_receipts_dir: Path = self.pending_exports_dir / "quarantine"
        self.project_tx_journals_dir: Path = self.root_dir / "project_tx_journals"
        self.quarantined_project_tx_dir: Path = self.project_tx_journals_dir / "quarantine"

        self.privacy_mode: str = privacy_mode if privacy_mode in VALID_HISTORY_MODES else "saved_or_copied"
        self.max_items: int = max(1, int(max_items))
        self.max_storage_mb: int = max(5, int(max_storage_mb))
        self.max_age_days: int = max(0, int(max_age_days))
        self.enable_ocr_indexing: bool = bool(enable_ocr_indexing)
        self.retain_hdr_sources: bool = bool(retain_hdr_sources)
        self.thumbnail_size: Tuple[int, int] = thumbnail_size

        self._lock = threading.RLock()
        self._fts5_supported: bool = False
        self._recovered_from_corruption: bool = False
        self.last_migration_backup_path: Optional[Path] = None
        self._thumb_memory_cache: "OrderedDict[str, Image.Image]" = OrderedDict()
        self._thumb_cache_capacity: int = 160
        self._entry_memory_cache: "OrderedDict[str, HistoryEntry]" = OrderedDict()
        self._entry_cache_capacity: int = 512
        self._cached_stats: Optional[HistoryStorageStats] = None
        self._stats_dirty: bool = True
        self._project_update_seq: Dict[str, int] = {}
        self._revision_seq: int = 1
        self._pending_export_receipts: "OrderedDict[str, PendingHistoryExportReceipt]" = OrderedDict()
        self._transient_unpersisted_receipts: Dict[str, PendingHistoryExportReceipt] = {}
        self.unresolved_journal_failures: Dict[str, str] = {}
        self.unresolved_project_transactions: Dict[str, str] = {}
        self.recovered_project_transactions: List[str] = []
        self.quarantined_project_tx_paths: List[Path] = []
        self._on_before_managed_write_hook: Optional[Callable[[str, Path], None]] = None
        self._on_before_tombstoned_receipt_unlink_hook: Optional[Callable[[Path], None]] = None
        self._on_before_intent_register_hook: Optional[Callable[[ProjectUpdateTransactionJournal], None]] = None
        self._on_before_live_replace_hook: Optional[Callable[[ProjectUpdateTransactionJournal], None]] = None
        self._on_after_sqlite_commit_hook: Optional[Callable[[ProjectUpdateTransactionJournal], None]] = None
        self.startup_discovered_receipts: List[PendingHistoryExportReceipt] = []
        self.last_reconciliation_report: PendingExportReconciliationReport = PendingExportReconciliationReport()
        self.reconciliation_history: List[PendingExportReconciliationReport] = []
        self._unacknowledged_auto_reconciled_count: int = 0
        self._unacknowledged_auto_report: Optional[PendingExportReconciliationReport] = None
        self._initial_invalid_receipt_keys: List[str] = []
        self._initial_quarantined_paths: List[str] = []
        self._initial_errors: List[str] = []
        self.quarantined_receipt_paths: List[Path] = []
        self._initial_skipped_deleted_count: int = 0
        self._in_reconcile: bool = False
        self._auto_reconcile_on_startup: bool = bool(auto_reconcile_on_startup)
        self._startup_reconcile_done = threading.Event()
        self._startup_reconcile_done.set()
        self._startup_reconcile_thread: Optional[threading.Thread] = None
        self.history_persistence_errors: List[str] = []
        self._deleted_capture_ids: set[str] = set()
        self._deleted_hdr_capture_uids: set[str] = set()
        self._shutdown_event = threading.Event()
        self._shutdown_completed_cleanly: bool = True
        self._shutdown_unfinished_workers: List[str] = []
        self._reconcile_worker_ident: Optional[int] = None
        self._bg_ocr_threads: List[threading.Thread] = []
        self._bg_ocr_semaphore = threading.BoundedSemaphore(2)
        self._verified_dir_identities: Dict[Tuple[str, ...], Tuple[int, int]] = {}
        self.pending_cleanup_failures: Dict[str, str] = {}

        self._validate_history_root_and_managed_dirs(create_missing=False)
        self._initialize_database()
        self._recover_incomplete_project_transactions()
        self._recover_incomplete_cleanup_transactions()
        self._load_pending_receipts_from_disk()
        if self._auto_reconcile_on_startup and (
            self._pending_export_receipts
            or self._initial_invalid_receipt_keys
            or self._initial_skipped_deleted_count > 0
            or self.unresolved_journal_failures
        ):
            self.schedule_startup_reconciliation()

    @property
    def recovered_from_corruption(self) -> bool:
        return self._recovered_from_corruption

    def _verify_root_and_db_sidecars_safe(self) -> None:
        """Re-verifies root ancestry, stable root directory identity, and DB + sidecars before SQLite open."""
        _validate_root_ancestry_no_reparse(self.root_dir)
        if _is_symlink_or_reparse_point(self.root_dir):
            raise UnsafeHistoryPathError(
                f"History root '{self.root_dir}' is a symlink, junction, or reparse point."
            )
        if self.root_dir.exists():
            if not self.root_dir.is_dir():
                raise UnsafeHistoryPathError(
                    f"History root '{self.root_dir}' exists but is not a directory."
                )
            st_root = os.lstat(str(self.root_dir))
            cur_id = (int(st_root.st_dev), int(st_root.st_ino))
            prev_id = self._verified_dir_identities.get(())
            if prev_id is not None and prev_id != cur_id:
                raise UnsafeHistoryPathError(
                    f"History root '{self.root_dir}' changed directory identity after initialization."
                )
            self._verified_dir_identities[()] = cur_id
        if _is_symlink_or_reparse_point(self.db_path):
            raise UnsafeHistoryPathError(
                f"History database path '{self.db_path}' is a symlink or reparse point."
            )
        for suf in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.db_path) + suf)
            if _is_symlink_or_reparse_point(sidecar):
                raise UnsafeHistoryPathError(
                    f"History database sidecar '{sidecar}' is a symlink or reparse point."
                )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Commit/rollback AND close each connection, verifying root/DB safety first."""
        self._verify_root_and_db_sidecars_safe()
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _validate_history_root_and_managed_dirs(self, *, create_missing: bool = False) -> None:
        """
        Preflight validation executed BEFORE any constructor mkdir, SQLite open, or DB quarantine:
          - Rejects a symlink, Windows junction, or Windows reparse point anywhere in `self.root_dir`
            ancestry, at `self.root_dir`, `self.db_path`, WAL/SHM/rollback-journal sidecars,
            migration backup destinations, or any existing managed subdirectory (`images`, `thumbnails`,
            `hdr_sources`, `projects`, `pending_exports`, `pending_exports/quarantine`,
            `project_tx_journals`, `project_tx_journals/quarantine`).
          - Records verified `(st_dev, st_ino)` directory identities for root and managed subdirs.
          - Raises `UnsafeHistoryPathError` before touching the filesystem if any check fails.
        """
        self._verify_root_and_db_sidecars_safe()
        for bak_name in ("history.db.bak", "history.db.v1.bak", "history.db.v2.bak"):
            bak_p = self.root_dir / bak_name
            if _is_symlink_or_reparse_point(bak_p):
                raise UnsafeHistoryPathError(
                    f"History migration backup path '{bak_p}' is a symlink or reparse point."
                )

        all_managed = (
            ("images",),
            ("thumbnails",),
            ("hdr_sources",),
            ("projects",),
            ("pending_exports",),
            ("pending_exports", "quarantine"),
            ("project_tx_journals",),
            ("project_tx_journals", "quarantine"),
        )
        for rel_parts in all_managed:
            try:
                res_dir = self._validate_managed_subdir(rel_parts, require_exists=False)
                if res_dir.exists():
                    st_d = os.lstat(str(res_dir))
                    cur_id = (int(st_d.st_dev), int(st_d.st_ino))
                    prev_id = self._verified_dir_identities.get(rel_parts)
                    if prev_id is not None and prev_id != cur_id:
                        raise UnsafeHistoryPathError(
                            f"Managed directory '{res_dir}' changed identity after initialization."
                        )
                    self._verified_dir_identities[rel_parts] = cur_id
            except ValueError as exc:
                raise UnsafeHistoryPathError(str(exc)) from exc

        if create_missing:
            if not self.root_dir.exists():
                self.root_dir.mkdir(parents=True, exist_ok=True)
            self._verify_root_and_db_sidecars_safe()
            for rel_parts in (
                ("images",),
                ("thumbnails",),
                ("hdr_sources",),
                ("projects",),
                ("pending_exports",),
                ("project_tx_journals",),
            ):
                child = self.root_dir.joinpath(*rel_parts)
                if not child.exists():
                    child.mkdir(parents=False, exist_ok=True)
                try:
                    res_dir = self._validate_managed_subdir(rel_parts, require_exists=True)
                    st_d = os.lstat(str(res_dir))
                    cur_id = (int(st_d.st_dev), int(st_d.st_ino))
                    prev_id = self._verified_dir_identities.get(rel_parts)
                    if prev_id is not None and prev_id != cur_id:
                        raise UnsafeHistoryPathError(
                            f"Managed directory '{res_dir}' changed identity after creation."
                        )
                    self._verified_dir_identities[rel_parts] = cur_id
                except ValueError as exc:
                    raise UnsafeHistoryPathError(str(exc)) from exc

    def _initialize_database(self) -> None:
        with self._lock:
            self._validate_history_root_and_managed_dirs(create_missing=True)

            if self.db_path.exists():
                try:
                    raw_head = self.db_path.read_bytes()[:16]
                    if raw_head and raw_head != b"SQLite format 3\x00":
                        raise sqlite3.DatabaseError("Invalid SQLite file header")
                    with self._connect() as conn:
                        res = conn.execute("PRAGMA quick_check").fetchone()
                        if not res or str(res[0]).lower() != "ok":
                            raise sqlite3.DatabaseError("PRAGMA quick_check failed")
                except (UnsafeHistoryPathError, HistoryDatabaseOperationalError):
                    raise
                except sqlite3.DatabaseError as exc:
                    if _is_sqlite_corruption_error(exc):
                        self._quarantine_corrupted_db()
                    else:
                        err_m = (
                            f"HistoryDatabaseOperationalError: Non-corruption SQLite error during startup "
                            f"({type(exc).__name__}: {exc}); database and sidecars preserved untouched."
                        )
                        self.history_persistence_errors.append(err_m)
                        raise HistoryDatabaseOperationalError(err_m) from exc
                except OSError as exc:
                    err_m = (
                        f"HistoryDatabaseOperationalError: I/O error reading History database "
                        f"({type(exc).__name__}: {exc}); database and sidecars preserved untouched."
                    )
                    self.history_persistence_errors.append(err_m)
                    raise HistoryDatabaseOperationalError(err_m) from exc

            try:
                self._create_or_migrate_schema()
            except (UnsafeHistoryPathError, HistoryDatabaseOperationalError):
                raise
            except sqlite3.DatabaseError as exc:
                if _is_sqlite_corruption_error(exc):
                    self._quarantine_corrupted_db()
                    self._create_or_migrate_schema()
                else:
                    err_m = (
                        f"HistoryDatabaseOperationalError: Non-corruption SQLite error during schema init "
                        f"({type(exc).__name__}: {exc}); database and sidecars preserved untouched."
                    )
                    self.history_persistence_errors.append(err_m)
                    raise HistoryDatabaseOperationalError(err_m) from exc

    def _quarantine_corrupted_db(self) -> None:
        """
        Safely moves a confirmed-corrupted SQLite file and its companions aside using a unique
        non-overwriting name. Never deletes the original DB on rename failure (fails closed).
        """
        self._verify_root_and_db_sidecars_safe()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        ms = int((time.time() % 1.0) * 1000)
        backup_path: Optional[Path] = None
        for _ in range(32):
            cand = self.root_dir / f"history.corrupt.{ts}_{ms:03d}_{secrets.token_hex(4)}.db"
            if not cand.exists() and not _is_symlink_or_reparse_point(cand):
                backup_path = cand
                break
        if backup_path is None:
            raise HistoryDatabaseOperationalError(
                "Could not allocate a unique non-overwriting quarantine filename for corrupted history.db."
            )

        if self.db_path.exists():
            try:
                os.replace(str(self.db_path), str(backup_path))
                _sync_parent_directory(self.root_dir)
            except BaseException as exc:
                err_m = (
                    f"HistoryDatabaseOperationalError: Failed to quarantine corrupted history.db "
                    f"to '{backup_path.name}' ({type(exc).__name__}: {exc}); original database preserved."
                )
                self.history_persistence_errors.append(err_m)
                raise HistoryDatabaseOperationalError(err_m) from exc

        # Move any WAL/SHM/rollback-journal companions alongside the quarantined DB
        for suf in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.db_path) + suf)
            if sidecar.exists() and not _is_symlink_or_reparse_point(sidecar):
                sidecar_dest = Path(str(backup_path) + suf)
                try:
                    os.replace(str(sidecar), str(sidecar_dest))
                except OSError:
                    # Only unlink sidecar if DB itself was already quarantined and sidecar cannot be moved
                    try:
                        sidecar.unlink(missing_ok=True)
                    except OSError:
                        pass
        _sync_parent_directory(self.root_dir)
        self._recovered_from_corruption = True

    def _backup_pre_migration_db(self, from_version: int) -> Optional[Path]:
        """
        Create a consistent, verified SQLite snapshot backup of an existing v1/v2 `history.db`
        prior to v3 migration using `sqlite3.Connection.backup()` + `PRAGMA quick_check`.
        Fails closed (raises `HistoryDatabaseOperationalError`) if backup or verification fails.
        """
        if not self.db_path.exists() or from_version <= 0 or from_version >= HISTORY_SCHEMA_VERSION:
            return None
        self._verify_root_and_db_sidecars_safe()
        versioned_bak = self.root_dir / f"history.db.v{from_version}.bak"
        generic_bak = self.root_dir / "history.db.bak"
        for bp in (versioned_bak, generic_bak):
            if _is_symlink_or_reparse_point(bp):
                raise UnsafeHistoryPathError(
                    f"Migration backup destination '{bp}' is a symlink or reparse point."
                )

        tmp_bak = self.root_dir / f".history.db.v{from_version}.bak.tmp.{os.getpid()}.{secrets.token_hex(4)}"
        try:
            # Reserve exclusive temp file first
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(str(tmp_bak), flags, 0o600)
            os.close(fd)

            src_conn = sqlite3.connect(str(self.db_path), timeout=10.0)
            try:
                dst_conn = sqlite3.connect(str(tmp_bak), timeout=10.0)
                try:
                    src_conn.backup(dst_conn)
                    chk = dst_conn.execute("PRAGMA quick_check").fetchone()
                    if not chk or str(chk[0]).lower() != "ok":
                        raise HistoryDatabaseOperationalError(
                            f"Pre-migration backup failed PRAGMA quick_check: {chk!r}"
                        )
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()

            with open(tmp_bak, "rb") as fh_s:
                try:
                    os.fsync(fh_s.fileno())
                except OSError as fs_exc:
                    if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                        raise
            os.replace(str(tmp_bak), str(versioned_bak))
            _sync_parent_directory(self.root_dir)
            _atomic_copy_file_verified(versioned_bak, generic_bak)
            self.last_migration_backup_path = versioned_bak
            return versioned_bak
        except (UnsafeHistoryPathError, HistoryDatabaseOperationalError):
            try:
                if tmp_bak.exists():
                    tmp_bak.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except Exception as exc:
            try:
                if tmp_bak.exists():
                    tmp_bak.unlink(missing_ok=True)
            except OSError:
                pass
            err_m = (
                f"HistoryDatabaseOperationalError: Failed to create verified pre-migration backup "
                f"for schema v{from_version} ({type(exc).__name__}: {exc}); refusing to advance schema."
            )
            self.history_persistence_errors.append(err_m)
            raise HistoryDatabaseOperationalError(err_m) from exc

    def _create_or_migrate_schema(self) -> None:
        pre_migration_ver = 0
        if self.db_path.exists() and self.db_path.stat().st_size > 0:
            try:
                with self._connect() as conn:
                    tbl = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='captures'"
                    ).fetchone()
                    if tbl is not None:
                        meta_tbl = conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_meta'"
                        ).fetchone()
                        if meta_tbl is not None:
                            r_ver = conn.execute(
                                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                            ).fetchone()
                            pre_migration_ver = int(r_ver["value"]) if r_ver else 1
                        else:
                            pre_migration_ver = 1
            except Exception:
                pre_migration_ver = 0

        if 0 < pre_migration_ver < HISTORY_SCHEMA_VERSION:
            self._backup_pre_migration_db(pre_migration_ver)

        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
            current_ver = int(row["value"]) if row else pre_migration_ver

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS captures (
                    capture_id TEXT PRIMARY KEY,
                    timestamp_utc REAL NOT NULL,
                    date_iso TEXT NOT NULL,
                    image_path TEXT NOT NULL,
                    thumbnail_path TEXT NOT NULL,
                    external_save_path TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    file_size_bytes INTEGER NOT NULL DEFAULT 0,
                    favorite INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL DEFAULT '',
                    ocr_available INTEGER NOT NULL DEFAULT 0,
                    ocr_text TEXT NOT NULL DEFAULT '',
                    capture_mode TEXT NOT NULL DEFAULT 'region',
                    schema_version INTEGER NOT NULL DEFAULT 3,
                    is_hdr_capture INTEGER NOT NULL DEFAULT 0,
                    has_hdr_source INTEGER NOT NULL DEFAULT 0,
                    hdr_source_path TEXT NOT NULL DEFAULT '',
                    project_manifest_path TEXT NOT NULL DEFAULT '',
                    hdr_capture_uid TEXT NOT NULL DEFAULT '',
                    tone_map_mode TEXT NOT NULL DEFAULT 'sdr_exact_knee',
                    tone_map_params_json TEXT NOT NULL DEFAULT '{}',
                    source_peak_nits REAL NOT NULL DEFAULT 80.0,
                    sdr_white_nits REAL NOT NULL DEFAULT 203.0,
                    monitor_id TEXT NOT NULL DEFAULT '',
                    color_space TEXT NOT NULL DEFAULT 'sRGB'
                )
                """
            )

            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(captures)").fetchall()
            }
            migrations = [
                ("external_save_path", "ALTER TABLE captures ADD COLUMN external_save_path TEXT NOT NULL DEFAULT ''"),
                ("favorite", "ALTER TABLE captures ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0"),
                ("title", "ALTER TABLE captures ADD COLUMN title TEXT NOT NULL DEFAULT ''"),
                ("ocr_available", "ALTER TABLE captures ADD COLUMN ocr_available INTEGER NOT NULL DEFAULT 0"),
                ("ocr_text", "ALTER TABLE captures ADD COLUMN ocr_text TEXT NOT NULL DEFAULT ''"),
                ("capture_mode", "ALTER TABLE captures ADD COLUMN capture_mode TEXT NOT NULL DEFAULT 'region'"),
                ("schema_version", f"ALTER TABLE captures ADD COLUMN schema_version INTEGER NOT NULL DEFAULT {HISTORY_SCHEMA_VERSION}"),
                ("is_hdr_capture", "ALTER TABLE captures ADD COLUMN is_hdr_capture INTEGER NOT NULL DEFAULT 0"),
                ("has_hdr_source", "ALTER TABLE captures ADD COLUMN has_hdr_source INTEGER NOT NULL DEFAULT 0"),
                ("hdr_source_path", "ALTER TABLE captures ADD COLUMN hdr_source_path TEXT NOT NULL DEFAULT ''"),
                ("project_manifest_path", "ALTER TABLE captures ADD COLUMN project_manifest_path TEXT NOT NULL DEFAULT ''"),
                ("hdr_capture_uid", "ALTER TABLE captures ADD COLUMN hdr_capture_uid TEXT NOT NULL DEFAULT ''"),
                ("tone_map_mode", "ALTER TABLE captures ADD COLUMN tone_map_mode TEXT NOT NULL DEFAULT 'sdr_exact_knee'"),
                ("tone_map_params_json", "ALTER TABLE captures ADD COLUMN tone_map_params_json TEXT NOT NULL DEFAULT '{}'"),
                ("source_peak_nits", "ALTER TABLE captures ADD COLUMN source_peak_nits REAL NOT NULL DEFAULT 80.0"),
                ("sdr_white_nits", "ALTER TABLE captures ADD COLUMN sdr_white_nits REAL NOT NULL DEFAULT 203.0"),
                ("monitor_id", "ALTER TABLE captures ADD COLUMN monitor_id TEXT NOT NULL DEFAULT ''"),
                ("color_space", "ALTER TABLE captures ADD COLUMN color_space TEXT NOT NULL DEFAULT 'sRGB'"),
            ]
            for col_name, ddl in migrations:
                if col_name not in existing_cols:
                    conn.execute(ddl)

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS capture_variants (
                    variant_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    capture_id TEXT NOT NULL,
                    variant_role TEXT NOT NULL DEFAULT 'sdr_png',
                    format_code TEXT NOT NULL DEFAULT 'png',
                    file_path TEXT NOT NULL DEFAULT '',
                    file_size_bytes INTEGER NOT NULL DEFAULT 0,
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    is_managed INTEGER NOT NULL DEFAULT 1,
                    preset_id TEXT NOT NULL DEFAULT '',
                    tone_map_params_json TEXT NOT NULL DEFAULT '{}',
                    annotations_json TEXT NOT NULL DEFAULT '[]',
                    annotation_white_nits REAL NOT NULL DEFAULT 203.0,
                    created_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(capture_id, variant_role, file_path),
                    FOREIGN KEY(capture_id) REFERENCES captures(capture_id) ON DELETE CASCADE
                )
                """
            )
            existing_var_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(capture_variants)").fetchall()
            }
            for vcol_name, vddl in (
                ("annotations_json", "ALTER TABLE capture_variants ADD COLUMN annotations_json TEXT NOT NULL DEFAULT '[]'"),
                ("annotation_white_nits", "ALTER TABLE capture_variants ADD COLUMN annotation_white_nits REAL NOT NULL DEFAULT 203.0"),
            ):
                if vcol_name not in existing_var_cols:
                    conn.execute(vddl)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_capture_variants_cid ON capture_variants(capture_id)")

            if "project_revision" not in existing_cols:
                conn.execute("ALTER TABLE captures ADD COLUMN project_revision INTEGER NOT NULL DEFAULT 1")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS capture_projects (
                    capture_id TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    hdr_capture_uid TEXT NOT NULL DEFAULT '',
                    hdr_source_path TEXT NOT NULL DEFAULT '',
                    project_manifest_path TEXT NOT NULL DEFAULT '',
                    crop_metadata_json TEXT NOT NULL DEFAULT '{}',
                    tone_map_params_json TEXT NOT NULL DEFAULT '{}',
                    annotations_json TEXT NOT NULL DEFAULT '[]',
                    annotation_white_nits REAL NOT NULL DEFAULT 203.0,
                    project_revision INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY(capture_id) REFERENCES captures(capture_id) ON DELETE CASCADE
                )
                """
            )
            existing_proj_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(capture_projects)").fetchall()
            }
            if "project_revision" not in existing_proj_cols:
                conn.execute("ALTER TABLE capture_projects ADD COLUMN project_revision INTEGER NOT NULL DEFAULT 1")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deleted_captures (
                    capture_id TEXT PRIMARY KEY,
                    hdr_capture_uid TEXT NOT NULL DEFAULT '',
                    deleted_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_journal_failures (
                    receipt_key TEXT PRIMARY KEY,
                    capture_id TEXT NOT NULL DEFAULT '',
                    hdr_capture_uid TEXT NOT NULL DEFAULT '',
                    error_text TEXT NOT NULL DEFAULT '',
                    receipt_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT '',
                    failure_generation INTEGER NOT NULL DEFAULT 1,
                    state_revision INTEGER NOT NULL DEFAULT 0,
                    payload_sha256 TEXT NOT NULL DEFAULT ''
                )
                """
            )
            existing_pjf_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(pending_journal_failures)").fetchall()
            }
            for pjf_col, pjf_ddl in (
                ("failure_generation", "ALTER TABLE pending_journal_failures ADD COLUMN failure_generation INTEGER NOT NULL DEFAULT 1"),
                ("state_revision", "ALTER TABLE pending_journal_failures ADD COLUMN state_revision INTEGER NOT NULL DEFAULT 0"),
                ("payload_sha256", "ALTER TABLE pending_journal_failures ADD COLUMN payload_sha256 TEXT NOT NULL DEFAULT ''"),
            ):
                if pjf_col not in existing_pjf_cols:
                    conn.execute(pjf_ddl)

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS project_update_transactions (
                    tx_id TEXT PRIMARY KEY,
                    capture_id TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    target_revision INTEGER NOT NULL DEFAULT 1,
                    prior_revision INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'committed',
                    target_files_json TEXT NOT NULL DEFAULT '{}',
                    committed_at TEXT NOT NULL DEFAULT '',
                    plan_sha256 TEXT NOT NULL DEFAULT ''
                )
                """
            )
            existing_tx_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(project_update_transactions)").fetchall()
            }
            if "plan_sha256" not in existing_tx_cols:
                conn.execute("ALTER TABLE project_update_transactions ADD COLUMN plan_sha256 TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_project_update_tx_cid ON project_update_transactions(capture_id, target_revision DESC)"
            )

            conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_ts ON captures(timestamp_utc DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_fav ON captures(favorite DESC, timestamp_utc DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_size ON captures(file_size_bytes DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_ocr ON captures(ocr_available, timestamp_utc DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_hdr_uid ON captures(hdr_capture_uid)")

            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS captures_fts USING fts5(
                        capture_id UNINDEXED,
                        title,
                        filename,
                        date_iso,
                        ocr_text
                    )
                    """
                )
                self._fts5_supported = True
            except sqlite3.OperationalError:
                self._fts5_supported = False

            if current_ver < HISTORY_SCHEMA_VERSION:
                # Backfill existing v0.2.0 rows into capture_variants so every legacy SDR row has normalized variants
                legacy_rows = conn.execute(
                    """
                    SELECT capture_id, date_iso, image_path, external_save_path, width, height, file_size_bytes
                    FROM captures
                    """
                ).fetchall()
                for lr in legacy_rows:
                    cid = str(lr["capture_id"])
                    img_p = str(lr["image_path"] or "")
                    ext_p = str(lr["external_save_path"] or "")
                    w_val = int(lr["width"] or 0)
                    h_val = int(lr["height"] or 0)
                    sz_val = int(lr["file_size_bytes"] or 0)
                    dt_iso = str(lr["date_iso"] or "")
                    if img_p:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO capture_variants(
                                capture_id, variant_role, format_code, file_path,
                                file_size_bytes, width, height, is_managed, created_at
                            ) VALUES (?, 'sdr_png', 'png', ?, ?, ?, ?, 1, ?)
                            """,
                            (cid, img_p, sz_val, w_val, h_val, dt_iso),
                        )
                    if ext_p and ext_p != img_p:
                        ext_suf = Path(ext_p).suffix.lower().lstrip(".") or "png"
                        ext_role = f"external_{ext_suf}"
                        try:
                            ext_sz = int(Path(ext_p).stat().st_size) if Path(ext_p).is_file() else sz_val
                        except Exception:
                            ext_sz = sz_val
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO capture_variants(
                                capture_id, variant_role, format_code, file_path,
                                file_size_bytes, width, height, is_managed, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                            """,
                            (cid, ext_role, ext_suf, ext_p, ext_sz, w_val, h_val, dt_iso),
                        )

                conn.execute("UPDATE captures SET schema_version = ? WHERE schema_version < ?", (HISTORY_SCHEMA_VERSION, HISTORY_SCHEMA_VERSION))
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                    (str(HISTORY_SCHEMA_VERSION),),
                )
                if self._fts5_supported:
                    self._rebuild_fts_index(conn)

            # Load persisted deleted capture tombstones and monotonic revision_seq
            for d_row in conn.execute("SELECT capture_id, hdr_capture_uid FROM deleted_captures").fetchall():
                dcid = str(d_row["capture_id"] or "")
                duid = str(d_row["hdr_capture_uid"] or "")
                if dcid:
                    self._deleted_capture_ids.add(dcid)
                if duid:
                    self._deleted_hdr_capture_uids.add(duid)

            max_rev = 1
            r_seq = conn.execute("SELECT value FROM schema_meta WHERE key = 'revision_seq'").fetchone()
            if r_seq is not None:
                try:
                    max_rev = max(max_rev, int(r_seq["value"]))
                except Exception:
                    pass
            for p_row in conn.execute("SELECT capture_id, project_revision FROM captures").fetchall():
                pr_val = max(1, int(p_row["project_revision"] or 1))
                self._project_update_seq[str(p_row["capture_id"])] = pr_val
                max_rev = max(max_rev, pr_val)
            for cp_row in conn.execute("SELECT capture_id, project_revision FROM capture_projects").fetchall():
                cpr_val = max(1, int(cp_row["project_revision"] or 1))
                cid_k = str(cp_row["capture_id"])
                self._project_update_seq[cid_k] = max(self._project_update_seq.get(cid_k, 1), cpr_val)
                max_rev = max(max_rev, cpr_val)
            if self.projects_dir.is_dir():
                for pm_f in self.projects_dir.glob("*_project.json"):
                    try:
                        pm_d = json.loads(pm_f.read_text(encoding="utf-8"))
                        pm_rev = max(1, int(pm_d.get("project_revision", 1) or 1))
                        pm_cid = str(pm_d.get("capture_id", "") or "")
                        if pm_cid:
                            self._project_update_seq[pm_cid] = max(self._project_update_seq.get(pm_cid, 1), pm_rev)
                        max_rev = max(max_rev, pm_rev)
                    except Exception:
                        pass
            if self.pending_exports_dir.is_dir():
                for pe_f in self.pending_exports_dir.glob("pending_export_*.json"):
                    try:
                        pe_d = json.loads(pe_f.read_text(encoding="utf-8"))
                        max_rev = max(
                            max_rev,
                            int(pe_d.get("state_revision", 0) or 0),
                            int(pe_d.get("base_project_revision", 0) or 0),
                        )
                    except Exception:
                        pass
            self._revision_seq = max_rev
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('revision_seq', ?)",
                (str(self._revision_seq),),
            )
            conn.commit()

    def _rebuild_fts_index(self, conn: sqlite3.Connection) -> None:
        if not self._fts5_supported:
            return
        conn.execute("DELETE FROM captures_fts")
        rows = conn.execute(
            "SELECT capture_id, title, image_path, external_save_path, date_iso, ocr_text FROM captures"
        ).fetchall()
        for r in rows:
            fname = Path(r["external_save_path"] or r["image_path"]).name
            conn.execute(
                "INSERT INTO captures_fts(capture_id, title, filename, date_iso, ocr_text) VALUES (?, ?, ?, ?, ?)",
                (r["capture_id"], r["title"], fname, r["date_iso"], r["ocr_text"]),
            )

    def allocate_revision_token(self) -> int:
        """Allocates and persists a strictly increasing store-wide revision token."""
        with self._lock:
            self._revision_seq += 1
            tok = self._revision_seq
            try:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('revision_seq', ?)",
                        (str(tok),),
                    )
                    conn.commit()
            except Exception:
                pass
            return tok

    def get_project_revision(self, capture_id: str) -> int:
        """Returns the current persisted `project_revision` for `capture_id` (0 if not found)."""
        if not capture_id:
            return 0
        with self._lock:
            rev = int(self._project_update_seq.get(capture_id, 0) or 0)
            pm_file = self.projects_dir / f"{capture_id}_project.json"
            if pm_file.is_file():
                try:
                    pm_d = json.loads(pm_file.read_text(encoding="utf-8"))
                    rev = max(rev, int(pm_d.get("project_revision", 1) or 1))
                except Exception:
                    pass
            try:
                with self._connect() as conn:
                    r_cap = conn.execute(
                        "SELECT project_revision, project_manifest_path FROM captures WHERE capture_id = ?",
                        (capture_id,),
                    ).fetchone()
                    if r_cap is not None:
                        rev = max(rev, int(r_cap["project_revision"] or 1))
                        pm_p = str(r_cap["project_manifest_path"] or "")
                        if pm_p and Path(pm_p) != pm_file and Path(pm_p).is_file():
                            try:
                                pm_d2 = json.loads(Path(pm_p).read_text(encoding="utf-8"))
                                rev = max(rev, int(pm_d2.get("project_revision", 1) or 1))
                            except Exception:
                                pass
                    r_cp = conn.execute(
                        "SELECT project_revision FROM capture_projects WHERE capture_id = ?",
                        (capture_id,),
                    ).fetchone()
                    if r_cp is not None:
                        rev = max(rev, int(r_cp["project_revision"] or 1))
            except Exception:
                pass
            if rev > 0:
                self._project_update_seq[capture_id] = rev
                if rev > self._revision_seq:
                    self._revision_seq = rev
            return rev

    def find_capture_id_by_hdr_uid(self, hdr_capture_uid: str) -> Optional[str]:
        uid = str(hdr_capture_uid or "").strip()
        if not uid:
            return None
        with self._lock:
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT capture_id FROM captures WHERE hdr_capture_uid = ? ORDER BY timestamp_utc DESC LIMIT 1",
                        (uid,),
                    ).fetchone()
                    if row is not None:
                        return str(row["capture_id"])
            except Exception:
                pass
        return None

    def should_record_capture(self, *, was_saved_or_copied: bool, was_cancelled: bool = False) -> bool:
        if was_cancelled:
            return False
        if self.privacy_mode == "off":
            return False
        if self.privacy_mode == "saved_or_copied":
            return bool(was_saved_or_copied)
        if self.privacy_mode == "all_completed":
            return True
        return bool(was_saved_or_copied)

    def _generate_thumbnail_pil(self, pil_rgb: Image.Image) -> Image.Image:
        thumb = pil_rgb.copy()
        thumb.thumbnail(self.thumbnail_size, Image.Resampling.BILINEAR)
        return thumb

    def _set_cached_entry(self, entry: HistoryEntry) -> None:
        self._entry_memory_cache[entry.capture_id] = entry
        self._entry_memory_cache.move_to_end(entry.capture_id)
        while len(self._entry_memory_cache) > self._entry_cache_capacity:
            self._entry_memory_cache.popitem(last=False)

    def _load_variants_for_capture(self, conn: sqlite3.Connection, capture_id: str) -> List[HistoryVariantInfo]:
        rows = conn.execute(
            "SELECT * FROM capture_variants WHERE capture_id = ? ORDER BY variant_id ASC",
            (capture_id,),
        ).fetchall()
        out: List[HistoryVariantInfo] = []
        for r in rows:
            r_keys = r.keys()
            out.append(
                HistoryVariantInfo(
                    variant_id=int(r["variant_id"]),
                    capture_id=str(r["capture_id"]),
                    variant_role=str(r["variant_role"] or "sdr_png"),
                    format_code=str(r["format_code"] or "png"),
                    file_path=str(r["file_path"] or ""),
                    file_size_bytes=int(r["file_size_bytes"] or 0),
                    width=int(r["width"] or 0),
                    height=int(r["height"] or 0),
                    is_managed=bool(r["is_managed"]),
                    preset_id=str(r["preset_id"] or ""),
                    tone_map_params_json=str(r["tone_map_params_json"] or "{}"),
                    created_at=str(r["created_at"] or ""),
                    annotations_json=str(r["annotations_json"] or "[]") if "annotations_json" in r_keys else "[]",
                    annotation_white_nits=float(r["annotation_white_nits"] or 203.0) if "annotation_white_nits" in r_keys else 203.0,
                )
            )
        return out

    def get_capture_variants(self, capture_id: str) -> List[HistoryVariantInfo]:
        self._ensure_startup_reconciliation_settled()
        with self._lock, self._connect() as conn:
            return self._load_variants_for_capture(conn, capture_id)

    def upsert_capture_variant(
        self,
        capture_id: str,
        *,
        variant_role: str,
        format_code: str,
        file_path: Path | str,
        width: int = 0,
        height: int = 0,
        preset_id: str = "",
        tone_map_params: Optional[Any] = None,
        annotations: Optional[Sequence[Any]] = None,
        annotation_white_nits: Optional[float] = None,
    ) -> Optional[HistoryVariantInfo]:
        """Link a new or updated file variant (`.png`, `.exr`, `.jxr`) to an existing `capture_id`."""
        p = Path(file_path)
        p_str = str(p)
        try:
            fsize = int(p.stat().st_size) if p.is_file() else 0
        except Exception:
            fsize = 0
        managed = self._is_managed_path(p)
        tm_json = "{}"
        eff_nits = float(annotation_white_nits) if annotation_white_nits is not None else 203.0
        if tone_map_params is not None:
            if hasattr(tone_map_params, "to_dict"):
                tm_json = json.dumps(tone_map_params.to_dict(), sort_keys=True)
                if annotation_white_nits is None and hasattr(tone_map_params, "sdr_white_nits"):
                    eff_nits = float(tone_map_params.sdr_white_nits)
            elif isinstance(tone_map_params, dict):
                tm_json = json.dumps(tone_map_params, sort_keys=True)
        ann_json = (
            json.dumps([_serialize_annotation_item(a) for a in annotations])
            if annotations is not None
            else "[]"
        )
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with self._lock, self._connect() as conn:
            row_cap = conn.execute(
                "SELECT width, height, external_save_path FROM captures WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()
            if row_cap is None:
                return None
            eff_w = int(width) if width > 0 else int(row_cap["width"] or 0)
            eff_h = int(height) if height > 0 else int(row_cap["height"] or 0)
            conn.execute(
                """
                INSERT INTO capture_variants(
                    capture_id, variant_role, format_code, file_path,
                    file_size_bytes, width, height, is_managed, preset_id,
                    tone_map_params_json, annotations_json, annotation_white_nits, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(capture_id, variant_role, file_path) DO UPDATE SET
                    file_size_bytes = excluded.file_size_bytes,
                    width = excluded.width,
                    height = excluded.height,
                    preset_id = excluded.preset_id,
                    tone_map_params_json = excluded.tone_map_params_json,
                    annotations_json = CASE WHEN excluded.annotations_json != '[]' THEN excluded.annotations_json ELSE capture_variants.annotations_json END,
                    annotation_white_nits = excluded.annotation_white_nits,
                    created_at = excluded.created_at
                """,
                (
                    capture_id,
                    str(variant_role),
                    str(format_code).lower().lstrip("."),
                    p_str,
                    fsize,
                    eff_w,
                    eff_h,
                    1 if managed else 0,
                    str(preset_id or ""),
                    tm_json,
                    ann_json,
                    eff_nits,
                    now_iso,
                ),
            )
            if not managed and not str(row_cap["external_save_path"] or ""):
                conn.execute(
                    "UPDATE captures SET external_save_path = ? WHERE capture_id = ?",
                    (p_str, capture_id),
                )
            conn.commit()
            variants = self._load_variants_for_capture(conn, capture_id)
            self._entry_memory_cache.pop(capture_id, None)
            self._stats_dirty = True

        self._sync_project_manifest_variants(capture_id, variants)
        for v in variants:
            if v.variant_role == variant_role and v.file_path == p_str:
                return v
        return variants[-1] if variants else None

    def _sync_project_manifest_variants(self, capture_id: str, variants: Sequence[HistoryVariantInfo]) -> None:
        entry = self.get_entry(capture_id)
        if entry is None or not entry.project_manifest_path:
            return
        pm_path = Path(entry.project_manifest_path)
        if not pm_path.is_file():
            return
        try:
            manifest = HdrHistoryProjectManifest.from_json(pm_path.read_text(encoding="utf-8"))
            manifest.variants = [v.to_dict() for v in variants]
            manifest.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if _atomic_write_text is _DEFAULT_ATOMIC_WRITE_TEXT:
                self._safe_write_managed_text("manifest", manifest.to_json(), pm_path)
            else:
                self._confine_managed_target_for_io("manifest", pm_path, op_label="sync_manifest")
                _atomic_write_text(manifest.to_json(), pm_path)
        except Exception:
            pass

    def record_capture(
        self,
        image_source: Any = None,
        *,
        capture_mode: str = "region",
        title: str = "",
        ocr_text: str = "",
        external_save_path: Optional[Path | str] = None,
        favorite: bool = False,
        was_saved_or_copied: bool = True,
        was_cancelled: bool = False,
        timestamp_utc: Optional[float] = None,
        ocr_indexer: Optional[Callable[[Image.Image], str]] = None,
        hdr_doc: Optional[Any] = None,
        raw_scrgb_float: Optional[np.ndarray] = None,
        export_result: Optional[Any] = None,
        tone_map_params: Optional[Any] = None,
        annotations: Optional[Sequence[Any]] = None,
        annotation_white_nits: float = 203.0,
        crop_metadata: Optional[Any] = None,
        hdr_capture_uid: str = "",
        existing_capture_id: Optional[str] = None,
        retain_hdr_source: Optional[bool] = None,
        base_project_revision: Optional[int] = None,
        state_revision: Optional[int] = None,
    ) -> Optional[HistoryEntry]:
        if not self.should_record_capture(
            was_saved_or_copied=was_saved_or_copied,
            was_cancelled=was_cancelled,
        ):
            return None
        if existing_capture_id and str(existing_capture_id).strip() in self._deleted_capture_ids:
            return None

        from hdrstudio.color_science import (
            SCRGB_COLOR_SPACE_ID,
            compute_hdr_dynamic_range_stats,
            tone_map_scrgb_to_srgb,
            validate_genuine_hdr_source,
        )
        from hdrstudio.document import HdrCropMetadata, ToneMapParameters
        from hdrstudio.export_pipeline import prepare_export_scrgb_pixels
        from hdrstudio.exr_io import read_openexr_file, write_openexr_atomic
        from hdrstudio.jxr_wic import read_jxr_file

        # Resolve HDR document / float buffer / tone-map parameters if provided
        eff_hdr_uid = str(hdr_capture_uid or "").strip()
        if hdr_doc is not None and not eff_hdr_uid:
            eff_hdr_uid = str(getattr(hdr_doc, "capture_id", "") or "").strip()

        frozen_tm_from_export: Optional[ToneMapParameters] = None
        if export_result is not None and getattr(export_result, "frozen_tone_map_params", None) is not None:
            raw_ftm = getattr(export_result, "frozen_tone_map_params")
            if isinstance(raw_ftm, ToneMapParameters):
                frozen_tm_from_export = raw_ftm.clamped()
            elif isinstance(raw_ftm, dict) and raw_ftm:
                frozen_tm_from_export = ToneMapParameters.from_dict(raw_ftm)

        frozen_anns_from_export: Optional[List[Dict[str, Any]]] = None
        if export_result is not None and getattr(export_result, "frozen_annotations_snapshot", None) is not None:
            raw_fanns = getattr(export_result, "frozen_annotations_snapshot")
            frozen_anns_from_export = [_serialize_annotation_item(a) for a in (raw_fanns or [])]

        eff_tm_params: Optional[ToneMapParameters] = None
        if isinstance(tone_map_params, ToneMapParameters):
            eff_tm_params = tone_map_params.clamped()
        elif isinstance(tone_map_params, dict) and tone_map_params:
            eff_tm_params = ToneMapParameters.from_dict(tone_map_params)
        elif frozen_tm_from_export is not None:
            eff_tm_params = frozen_tm_from_export
        elif hdr_doc is not None and hasattr(hdr_doc, "tone_map_params"):
            eff_tm_params = getattr(hdr_doc, "tone_map_params")

        eff_annotations: List[Dict[str, Any]] = []
        if annotations is not None:
            eff_annotations = [_serialize_annotation_item(a) for a in annotations]
        elif frozen_anns_from_export is not None and (frozen_anns_from_export or not getattr(hdr_doc, "annotations_snapshot", None)):
            eff_annotations = list(frozen_anns_from_export)
        elif hdr_doc is not None and getattr(hdr_doc, "annotations_snapshot", None):
            eff_annotations = [_serialize_annotation_item(a) for a in hdr_doc.annotations_snapshot]

        eff_ann_white_nits = float(annotation_white_nits)
        if hdr_doc is not None and hasattr(hdr_doc, "annotation_reference_white_nits"):
            eff_ann_white_nits = float(getattr(hdr_doc, "annotation_reference_white_nits", eff_ann_white_nits))

        # Immutable provenance of the exported file variants (when export_result is provided)
        variant_tm_params: Optional[ToneMapParameters] = (
            frozen_tm_from_export if frozen_tm_from_export is not None else eff_tm_params
        )
        variant_annotations: List[Dict[str, Any]] = (
            list(frozen_anns_from_export)
            if (export_result is not None and getattr(export_result, "frozen_annotations_snapshot", None) is not None)
            else list(eff_annotations)
        )
        variant_ann_white_nits: float = (
            float(getattr(export_result, "frozen_annotation_white_nits", eff_ann_white_nits) or eff_ann_white_nits)
            if export_result is not None
            else eff_ann_white_nits
        )

        eff_crop_dict: Dict[str, Any] = {}
        if isinstance(crop_metadata, dict):
            eff_crop_dict = dict(crop_metadata)
        elif hasattr(crop_metadata, "to_dict"):
            eff_crop_dict = crop_metadata.to_dict()
        elif hdr_doc is not None and hasattr(getattr(hdr_doc, "crop_metadata", None), "to_dict"):
            eff_crop_dict = hdr_doc.crop_metadata.to_dict()

        # Extract genuine float scRGB pixels (with permanent redactions applied from both frozen and live annotations)
        scrgb_arr: Optional[np.ndarray] = None
        used_export_hdr_fallback: bool = False
        from hdrstudio.hdr_compositor import (
            composite_annotations_linear_scrgb,
            compute_delta_redaction_annotations,
            normalize_annotation_tool_and_mode,
            validate_permanent_redaction_annotations,
        )
        combined_redact = [
            a for a in (list(variant_annotations or []) + list(eff_annotations or []))
            if normalize_annotation_tool_and_mode(a)[0] == "redact"
        ]
        delta_live_redacts = compute_delta_redaction_annotations(variant_annotations, eff_annotations)
        cx_r = float(eff_crop_dict.get("crop_x", 0) or 0)
        cy_r = float(eff_crop_dict.get("crop_y", 0) or 0)

        if hdr_doc is not None and getattr(hdr_doc, "can_export_genuine_hdr", False):
            try:
                if combined_redact:
                    validate_permanent_redaction_annotations(
                        combined_redact,
                        int(getattr(hdr_doc, 'width', None) or hdr_doc.crop_metadata.crop_width),
                        int(getattr(hdr_doc, 'height', None) or hdr_doc.crop_metadata.crop_height),
                        crop_origin_xy=(cx_r, cy_r),
                    )
                scrgb_arr = prepare_export_scrgb_pixels(
                    hdr_doc,
                    annotations=combined_redact if combined_redact else None,
                    annotation_white_nits=eff_ann_white_nits,
                    composite_document_annotations=False,
                )
            except Exception as exc:
                if combined_redact:
                    err_m = f"PermanentRedactionPersistenceError: Failed to validate/scrub permanent redactions into HDR source: {exc}"
                    self.history_persistence_errors.append(err_m)
                    raise PermanentRedactionPersistenceError(err_m) from exc
                try:
                    scrgb_arr = hdr_doc.hdr_source.pixels_readonly.copy()
                except Exception:
                    scrgb_arr = None
        if scrgb_arr is None and raw_scrgb_float is not None:
            try:
                validate_genuine_hdr_source(raw_scrgb_float, is_hdr_surface=True)
                base_scrgb = np.ascontiguousarray(raw_scrgb_float[:, :, :3])
                if combined_redact:
                    validate_permanent_redaction_annotations(
                        combined_redact,
                        int(base_scrgb.shape[1]),
                        int(base_scrgb.shape[0]),
                        crop_origin_xy=(cx_r, cy_r),
                    )
                    scrgb_arr = composite_annotations_linear_scrgb(
                        base_scrgb,
                        combined_redact,
                        annotation_white_nits=eff_ann_white_nits,
                        crop_origin_xy=(cx_r, cy_r),
                    )
                else:
                    scrgb_arr = base_scrgb
            except Exception as exc:
                if combined_redact:
                    err_m = f"PermanentRedactionPersistenceError: Failed to validate/scrub permanent redactions into raw HDR float buffer: {exc}"
                    self.history_persistence_errors.append(err_m)
                    raise PermanentRedactionPersistenceError(err_m) from exc
                scrgb_arr = None
        if scrgb_arr is None and export_result is not None:
            exr_p = getattr(export_result, "hdr_exr_path", None)
            jxr_p = getattr(export_result, "hdr_jxr_path", None)
            base_scrgb_fb: Optional[np.ndarray] = None
            decode_err: Optional[Exception] = None
            if exr_p is not None and str(exr_p).strip():
                if Path(exr_p).is_file():
                    try:
                        base_scrgb_fb = read_openexr_file(exr_p).rgb_pixels
                        used_export_hdr_fallback = True
                    except Exception as exc:
                        decode_err = exc
                        base_scrgb_fb = None
                else:
                    decode_err = FileNotFoundError(f"Exported EXR file missing: {exr_p}")
            if base_scrgb_fb is None and jxr_p is not None and str(jxr_p).strip():
                if Path(jxr_p).is_file():
                    try:
                        from hdrstudio.jxr_wic import get_active_jxr_backend
                        base_scrgb_fb = read_jxr_file(
                            jxr_p,
                            allow_mock_test_backend=bool(getattr(get_active_jxr_backend(), "is_mock_test_backend", False)),
                        ).rgb_pixels
                        used_export_hdr_fallback = True
                    except Exception as exc:
                        decode_err = exc
                        base_scrgb_fb = None
                elif decode_err is None:
                    decode_err = FileNotFoundError(f"Exported JXR file missing: {jxr_p}")

            if base_scrgb_fb is not None:
                try:
                    if combined_redact:
                        validate_permanent_redaction_annotations(
                            combined_redact,
                            int(base_scrgb_fb.shape[1]),
                            int(base_scrgb_fb.shape[0]),
                            crop_origin_xy=(cx_r, cy_r),
                        )
                    if delta_live_redacts:
                        scrgb_arr = composite_annotations_linear_scrgb(
                            np.ascontiguousarray(base_scrgb_fb[:, :, :3]),
                            delta_live_redacts,
                            annotation_white_nits=eff_ann_white_nits,
                            crop_origin_xy=(cx_r, cy_r),
                        )
                    else:
                        scrgb_arr = np.ascontiguousarray(base_scrgb_fb[:, :, :3])
                except Exception as exc:
                    err_m = f"PermanentRedactionPersistenceError: Failed to apply live permanent redactions to exported HDR fallback: {exc}"
                    self.history_persistence_errors.append(err_m)
                    raise PermanentRedactionPersistenceError(err_m) from exc
            elif combined_redact and (decode_err is not None or delta_live_redacts):
                err_m = (
                    f"PermanentRedactionPersistenceError: Cannot persist permanent HDR redaction without a decodable "
                    f"HDR source or exported EXR/JXR file ({decode_err or 'no HDR source available'})."
                )
                self.history_persistence_errors.append(err_m)
                raise PermanentRedactionPersistenceError(err_m)

        is_hdr_cap = bool(
            scrgb_arr is not None
            or (hdr_doc is not None and getattr(hdr_doc, "can_export_genuine_hdr", False))
            or (export_result is not None and (getattr(export_result, "hdr_exr_path", None) or getattr(export_result, "hdr_jxr_path", None)))
        )

        project_differs_from_export = bool(
            export_result is not None
            and (
                (
                    eff_tm_params is not None
                    and variant_tm_params is not None
                    and eff_tm_params.to_dict() != variant_tm_params.to_dict()
                )
                or (eff_annotations != variant_annotations)
                or bool(delta_live_redacts)
            )
        )

        # Resolve SDR preview PIL image (consistent with editable project state)
        pil_rgb: Optional[Image.Image] = None
        if image_source is not None and not project_differs_from_export:
            pil_rgb = _to_pil_rgb(image_source)
        elif (
            not project_differs_from_export
            and export_result is not None
            and getattr(export_result, "sdr_png_path", None)
            and Path(export_result.sdr_png_path).is_file()
        ):
            with Image.open(str(export_result.sdr_png_path)) as im:
                pil_rgb = im.convert("RGB")
        elif (
            not project_differs_from_export
            and external_save_path is not None
            and Path(external_save_path).suffix.lower() in (".png", ".jpg", ".jpeg")
            and Path(external_save_path).is_file()
        ):
            with Image.open(str(external_save_path)) as im:
                pil_rgb = im.convert("RGB")
        elif scrgb_arr is not None:
            scrgb_for_sdr = scrgb_arr
            if hdr_doc is not None and getattr(hdr_doc, "can_export_genuine_hdr", False) and eff_annotations:
                try:
                    scrgb_for_sdr = prepare_export_scrgb_pixels(
                        hdr_doc,
                        annotations=eff_annotations,
                        annotation_white_nits=eff_ann_white_nits,
                        composite_document_annotations=False,
                    )
                except Exception:
                    scrgb_for_sdr = scrgb_arr
            elif used_export_hdr_fallback and eff_annotations:
                # scrgb_arr from export fallback already includes frozen annotations + delta_live_redacts;
                # composite any non-redact live annotations not already in variant_annotations
                non_redact_live = [
                    a for a in eff_annotations
                    if normalize_annotation_tool_and_mode(a)[0] != "redact"
                    and a not in (variant_annotations or [])
                ]
                if non_redact_live:
                    try:
                        scrgb_for_sdr = composite_annotations_linear_scrgb(
                            scrgb_arr,
                            non_redact_live,
                            annotation_white_nits=eff_ann_white_nits,
                            crop_origin_xy=(cx_r, cy_r),
                        )
                    except Exception:
                        scrgb_for_sdr = scrgb_arr
            elif eff_annotations:
                non_redact_all = [
                    a for a in eff_annotations
                    if normalize_annotation_tool_and_mode(a)[0] != "redact"
                ]
                if non_redact_all:
                    try:
                        scrgb_for_sdr = composite_annotations_linear_scrgb(
                            scrgb_arr,
                            non_redact_all,
                            annotation_white_nits=eff_ann_white_nits,
                            crop_origin_xy=(cx_r, cy_r),
                        )
                    except Exception:
                        scrgb_for_sdr = scrgb_arr
            srgb_u8 = tone_map_scrgb_to_srgb(
                scrgb_for_sdr,
                params=eff_tm_params if eff_tm_params is not None else ToneMapParameters(),
            )
            pil_rgb = Image.fromarray(srgb_u8, mode="RGB")
        elif hdr_doc is not None:
            srgb_u8 = hdr_doc.render_sdr_preview(eff_tm_params)
            pil_rgb = Image.fromarray(srgb_u8, mode="RGB")
        elif image_source is not None:
            pil_rgb = _to_pil_rgb(image_source)
        elif export_result is not None and getattr(export_result, "sdr_png_path", None) and Path(export_result.sdr_png_path).is_file():
            with Image.open(str(export_result.sdr_png_path)) as im:
                pil_rgb = im.convert("RGB")
        else:
            raise ValueError("record_capture requires image_source, hdr_doc, raw_scrgb_float, or export_result")

        if scrgb_arr is None and combined_redact:
            try:
                validate_permanent_redaction_annotations(
                    combined_redact,
                    int(pil_rgb.size[0]),
                    int(pil_rgb.size[1]),
                    crop_origin_xy=(cx_r, cy_r),
                )
            except Exception as exc:
                err_m = f"PermanentRedactionPersistenceError: Invalid permanent redaction geometry: {exc}"
                self.history_persistence_errors.append(err_m)
                raise PermanentRedactionPersistenceError(err_m) from exc

        w, h = pil_rgb.size
        now_ts = float(timestamp_utc) if timestamp_utc is not None else time.time()
        dt = datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone()
        date_iso = dt.strftime("%Y-%m-%d %H:%M:%S")

        with self._lock:
            # Check if this capture already exists in History (by existing_capture_id or matching hdr_capture_uid)
            resolved_cid: Optional[str] = str(existing_capture_id).strip() if existing_capture_id else None
            if not resolved_cid and eff_hdr_uid:
                with self._connect() as conn:
                    r_existing = conn.execute(
                        "SELECT capture_id FROM captures WHERE hdr_capture_uid = ? ORDER BY timestamp_utc DESC LIMIT 1",
                        (eff_hdr_uid,),
                    ).fetchone()
                    if r_existing is not None:
                        resolved_cid = str(r_existing["capture_id"])

            is_update = False
            if resolved_cid:
                with self._connect() as conn:
                    r_chk = conn.execute(
                        "SELECT capture_id, favorite, title, ocr_available, ocr_text, timestamp_utc, date_iso, hdr_source_path, has_hdr_source FROM captures WHERE capture_id = ?",
                        (resolved_cid,),
                    ).fetchone()
                    if r_chk is not None:
                        is_update = True
                        self._check_capture_has_no_unresolved_project_transaction(resolved_cid)
                        if not title:
                            title = str(r_chk["title"] or "")
                        if not ocr_text:
                            ocr_text = str(r_chk["ocr_text"] or "")
                        favorite = bool(favorite or r_chk["favorite"])
                        now_ts = float(r_chk["timestamp_utc"])
                        date_iso = str(r_chk["date_iso"])
                if is_update and export_result is not None:
                    cur_rev_existing = self.get_project_revision(resolved_cid)
                    stale_by_state = state_revision is not None and int(state_revision) > 0 and cur_rev_existing >= int(state_revision)
                    stale_by_base = (
                        (state_revision is None or int(state_revision) <= 0)
                        and base_project_revision is not None
                        and int(base_project_revision) > 0
                        and cur_rev_existing > int(base_project_revision)
                    )
                    if stale_by_state or stale_by_base:
                        return self.save_hdr_project_state(
                            resolved_cid,
                            tone_map_params=None,
                            annotations=None,
                            annotation_white_nits=None,
                            rendered_sdr_preview=None,
                            export_result=export_result,
                            base_project_revision=base_project_revision,
                            state_revision=state_revision,
                            use_overlay_export_roles=True,
                        )

            if not resolved_cid:
                stamp = dt.strftime("%Y%m%d_%H%M%S_%f")
                token = secrets.token_hex(4)
                resolved_cid = f"pw_{stamp}_{token}"

            capture_id = resolved_cid
            img_filename = f"{capture_id}.png"
            thumb_filename = f"{capture_id}_thumb.png"
            img_path = self.images_dir / img_filename
            thumb_path = self.thumbnails_dir / thumb_filename

            # Preflight confinement for preview & thumbnail managed dirs before writing anything
            self._confine_managed_target_for_io("preview", img_path, op_label="record_capture_preflight_preview")
            self._confine_managed_target_for_io("thumbnail", thumb_path, op_label="record_capture_preflight_thumb")

            # Durable transaction state for BOTH updates (preview, thumbnail, exr, manifest)
            # AND new inserts (prior_revision=0, existed=False): all affected roles are registered
            # in a `ProjectUpdateTransactionJournal` + SQLite `applying` intent marker BEFORE ANY
            # live file is written or replaced. On crash or rollback failure, startup recovery
            # restores all pre-existing files from verified `.tx_<id>.bak` backups and removes any
            # uncommitted newly created orphan files.
            eff_retain_hdr_plan = self.retain_hdr_sources if retain_hdr_source is None else bool(retain_hdr_source)
            planned_exr_path: Optional[Path] = (
                self.hdr_sources_dir / f"{capture_id}_source.exr"
                if (eff_retain_hdr_plan and scrgb_arr is not None)
                else None
            )
            planned_manifest_path: Optional[Path] = (
                self.projects_dir / f"{capture_id}_project.json"
                if (is_hdr_cap and (planned_exr_path is not None or eff_annotations or eff_tm_params is not None or is_update))
                else None
            )
            planned_role_targets: List[Tuple[str, Path]] = [
                ("preview", img_path),
                ("thumbnail", thumb_path),
            ]
            if planned_exr_path is not None:
                self._confine_managed_target_for_io("exr", planned_exr_path, op_label="record_capture_preflight_exr")
                planned_role_targets.append(("exr", planned_exr_path))
            if planned_manifest_path is not None:
                self._confine_managed_target_for_io("manifest", planned_manifest_path, op_label="record_capture_preflight_manifest")
                planned_role_targets.append(("manifest", planned_manifest_path))

            rc_tx_id: str = secrets.token_hex(8)
            rc_tx_journal: Optional[ProjectUpdateTransactionJournal] = None
            rc_tx_journal_path: Optional[Path] = None
            rc_tx_intent_registered: bool = False
            rc_tx_backups: Dict[str, Tuple[Path, Path, str, int]] = {}  # role -> (live_p, bak_p, sha, size)
            prior_snapshots: Dict[str, Tuple[Path, Optional[bytes], Optional[str]]] = {}

            def _snapshot_prior(role_name: str, target_p: Path) -> None:
                if role_name in prior_snapshots:
                    return
                if is_update and target_p.is_file() and not _is_symlink_or_reparse_point(target_p):
                    raw_b = target_p.read_bytes()
                    raw_sha = hashlib.sha256(raw_b).hexdigest()
                    prior_snapshots[role_name] = (target_p, raw_b, raw_sha)
                    if rc_tx_id:
                        _exp_d, rel_parts = self._managed_dir_for_write_role(role_name)
                        bak_name = f".{target_p.name}.tx_{rc_tx_id}.bak"
                        bak_p = _exp_d / bak_name
                        self._safe_write_managed_bytes_in_dir(
                            rel_parts,
                            bak_name,
                            raw_b,
                            suffix=".bak.tmp",
                            sync_parent=True,
                            op_label=f"record_capture_bak_{role_name}",
                        )
                        if hashlib.sha256(bak_p.read_bytes()).hexdigest() != raw_sha:
                            raise OSError(f"Backup hash verification failed for '{bak_p.name}'")
                        rc_tx_backups[role_name] = (target_p, bak_p, raw_sha, len(raw_b))
                else:
                    prior_snapshots[role_name] = (target_p, None, None)

            def _staged_path_for_role(role_name: str, live_p: Path, tx_id_val: str) -> Path:
                if role_name == "exr":
                    return live_p.parent / f".{live_p.stem}_redact_staged_{tx_id_val}.exr"
                if role_name == "preview":
                    return live_p.parent / f".{live_p.stem}_preview_staged_{tx_id_val}.png"
                if role_name == "thumbnail":
                    return live_p.parent / f".{live_p.stem}_thumb_staged_{tx_id_val}.png"
                if role_name == "manifest":
                    return live_p.parent / f".{live_p.stem}_manifest_staged_{tx_id_val}.json"
                raise ValueError(f"Unsupported role for staged path: {role_name!r}")

            for _pr_role, _pr_path in planned_role_targets:
                _snapshot_prior(_pr_role, _pr_path)

            prior_sql_snap: Dict[str, Any] = {}
            if is_update:
                with self._connect() as _pconn:
                    _cr = _pconn.execute("SELECT * FROM captures WHERE capture_id = ?", (capture_id,)).fetchone()
                    _cpr = _pconn.execute("SELECT * FROM capture_projects WHERE capture_id = ?", (capture_id,)).fetchone()
                    _cvr = _pconn.execute("SELECT * FROM capture_variants WHERE capture_id = ?", (capture_id,)).fetchall()
                    prior_sql_snap = {
                        "captures_row": dict(_cr) if _cr is not None else None,
                        "capture_projects_row": dict(_cpr) if _cpr is not None else None,
                        "capture_variants_rows": [dict(r) for r in _cvr],
                        "revision_seq": int((dict(_cr) if _cr is not None else {}).get("revision_seq", 1) or 1),
                    }
                _p_rev_cur = int(self._get_db_only_project_revision(capture_id))
            else:
                prior_sql_snap = {
                    "captures_row": None,
                    "capture_projects_row": None,
                    "capture_variants_rows": [],
                    "revision_seq": 0,
                }
                _p_rev_cur = 0

            _placeholder_sha = hashlib.sha256(b"").hexdigest()
            _prior_files_meta: Dict[str, Dict[str, Any]] = {}
            _staged_files_meta: Dict[str, Dict[str, Any]] = {}
            for _pr_role, _pr_path in planned_role_targets:
                if _pr_role in rc_tx_backups:
                    _lp, _bp, _bsha, _bsz = rc_tx_backups[_pr_role]
                    _prior_files_meta[_pr_role] = {
                        "path": str(_lp),
                        "existed": True,
                        "backup_path": str(_bp),
                        "sha256": _bsha,
                        "size": _bsz,
                    }
                    _staged_files_meta[_pr_role] = {
                        "final_path": str(_lp),
                        "staged_path": str(_staged_path_for_role(_pr_role, _lp, rc_tx_id)),
                        "sha256": _bsha,
                        "size": max(1, int(_bsz)),
                    }
                else:
                    _prior_files_meta[_pr_role] = {
                        "path": str(_pr_path),
                        "existed": False,
                        "backup_path": "",
                        "sha256": "",
                        "size": 0,
                    }
                    _staged_files_meta[_pr_role] = {
                        "final_path": str(_pr_path),
                        "staged_path": str(_staged_path_for_role(_pr_role, _pr_path, rc_tx_id)),
                        "sha256": _placeholder_sha,
                        "size": 1,
                    }

            if _prior_files_meta:
                rc_tx_journal_path = self.project_tx_journals_dir / f"project_tx_{capture_id}_{rc_tx_id}.json"
                rc_tx_journal = ProjectUpdateTransactionJournal(
                    schema_version=PROJECT_UPDATE_TX_SCHEMA_VERSION,
                    tx_id=rc_tx_id,
                    capture_id=capture_id,
                    prior_revision=_p_rev_cur,
                    target_revision=_p_rev_cur + 1,
                    phase="applying",
                    created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    prior_files=_prior_files_meta,
                    staged_files=_staged_files_meta,
                    prior_sqlite=prior_sql_snap,
                    journal_file_path=rc_tx_journal_path,
                )
                self._write_project_tx_journal(rc_tx_journal)
                with self._connect() as _iconn:
                    _iconn.execute(
                        "INSERT OR REPLACE INTO project_update_transactions "
                        "(tx_id, capture_id, schema_version, target_revision, prior_revision, status, target_files_json, plan_sha256, committed_at) "
                        "VALUES (?, ?, ?, ?, ?, 'applying', '{}', ?, '')",
                        (
                            rc_tx_id,
                            capture_id,
                            PROJECT_UPDATE_TX_SCHEMA_VERSION,
                            _p_rev_cur + 1,
                            _p_rev_cur,
                            rc_tx_journal.compute_plan_sha256(),
                        ),
                    )
                    _iconn.commit()
                rc_tx_intent_registered = True

            written_roles: List[Tuple[str, Path]] = []

            def _cleanup_rc_tx_artifacts(mark_status: str = "") -> None:
                all_baks_removed = True
                for _rk, (_lp, _bp, _bsha, _bsz) in rc_tx_backups.items():
                    try:
                        if _bp.exists():
                            self._safe_unlink_tx_aux_file(
                                str(_bp), role=_rk, target_path=_lp, tx_id=rc_tx_id, kind="backup"
                            )
                    except Exception as _ce:
                        all_baks_removed = False
                        self.pending_cleanup_failures[f"tx_bak:{capture_id}:{_rk}"] = str(_ce)
                    if _bp.exists():
                        all_baks_removed = False
                if rc_tx_journal_path is not None and all_baks_removed:
                    try:
                        if rc_tx_journal_path.exists():
                            self._safe_unlink_journal_file(rc_tx_journal_path, capture_id=capture_id, tx_id=rc_tx_id)
                    except Exception as _je:
                        self.pending_cleanup_failures[f"tx_journal:{capture_id}"] = str(_je)
                if mark_status and rc_tx_intent_registered:
                    try:
                        with self._connect() as _mconn:
                            _mconn.execute(
                                "UPDATE project_update_transactions SET status = ? WHERE tx_id = ?",
                                (mark_status, rc_tx_id),
                            )
                            _mconn.commit()
                    except Exception:
                        pass

            def _rollback_record_capture_files(reason_tag: str) -> None:
                rollback_failures: List[str] = []
                # Inspect ALL planned targets (plus any written_roles) in reverse order so
                # even a write helper that failed after replacing on disk (e.g. fsync EIO)
                # is verified and restored/unlinked against actual disk state.
                rb_targets: List[Tuple[str, Path]] = []
                seen_rb_roles: set[str] = set()
                for w_role, w_path in reversed(written_roles + planned_role_targets):
                    if w_role not in seen_rb_roles:
                        seen_rb_roles.add(w_role)
                        rb_targets.append((w_role, w_path))
                for w_role, w_path in rb_targets:
                    bak_entry = rc_tx_backups.get(w_role)
                    snap = prior_snapshots.get(w_role)
                    if bak_entry is not None:
                        _lp, _bp, orig_sha, orig_sz = bak_entry
                        try:
                            if w_path.is_file() and hashlib.sha256(w_path.read_bytes()).hexdigest() == orig_sha:
                                continue
                            bak_bytes = _bp.read_bytes()
                            if hashlib.sha256(bak_bytes).hexdigest() != orig_sha or len(bak_bytes) != orig_sz:
                                raise OSError(f"Verified backup '{_bp.name}' hash/size mismatch.")
                            _exp_d, rel_parts = self._managed_dir_for_write_role(w_role)
                            self._safe_write_managed_bytes_in_dir(
                                rel_parts,
                                w_path.name,
                                bak_bytes,
                                suffix=".rb.tmp",
                                sync_parent=True,
                                op_label=f"record_capture_rb_{reason_tag}",
                            )
                            if hashlib.sha256(w_path.read_bytes()).hexdigest() != orig_sha:
                                raise OSError(f"Post-rollback hash mismatch on '{w_path.name}'")
                        except Exception as rb_exc:
                            err_rb = f"RecordCaptureRollbackError({capture_id}, {w_role}): {rb_exc}"
                            rollback_failures.append(err_rb)
                            self.history_persistence_errors.append(err_rb)
                    elif snap is not None and snap[1] is not None:
                        _p, orig_b, orig_sha = snap
                        try:
                            if orig_sha and w_path.is_file() and hashlib.sha256(w_path.read_bytes()).hexdigest() == orig_sha:
                                continue
                            _exp_d, rel_parts = self._managed_dir_for_write_role(w_role)
                            self._safe_write_managed_bytes_in_dir(
                                rel_parts,
                                w_path.name,
                                orig_b,
                                suffix=".rb.tmp",
                                sync_parent=True,
                                op_label=f"record_capture_rb_{reason_tag}",
                            )
                            if orig_sha and hashlib.sha256(w_path.read_bytes()).hexdigest() != orig_sha:
                                raise OSError(f"Post-rollback hash mismatch on '{w_path.name}'")
                        except Exception as rb_exc:
                            err_rb = f"RecordCaptureRollbackError({capture_id}, {w_role}): {rb_exc}"
                            rollback_failures.append(err_rb)
                            self.history_persistence_errors.append(err_rb)
                    else:
                        try:
                            if w_path.exists() or _is_symlink_or_reparse_point(w_path):
                                self._safe_unlink_managed_file(w_role, w_path, label=f"record_capture_abort_{reason_tag}")
                        except Exception as ul_rb_exc:
                            err_rb = f"RecordCaptureRollbackUnlinkError({capture_id}, {w_role}): {ul_rb_exc}"
                            rollback_failures.append(err_rb)
                            self.history_persistence_errors.append(err_rb)
                if rollback_failures:
                    # CRITICAL: Preserve verified on-disk backups and journal for startup recovery!
                    joined = "; ".join(rollback_failures)
                    self.unresolved_project_transactions[capture_id] = joined
                    raise ProjectRollbackError(
                        f"Capture update rollback failed for '{capture_id}'; verified backups and "
                        f"transaction journal preserved for startup recovery: {joined}"
                    )
                else:
                    _cleanup_rc_tx_artifacts(mark_status="rolled_back")

            resolved_ocr = (ocr_text or "").strip()
            if not resolved_ocr and self.enable_ocr_indexing and ocr_indexer is not None:
                try:
                    resolved_ocr = (ocr_indexer(pil_rgb) or "").strip()
                except Exception:
                    resolved_ocr = ""

            ocr_avail = bool(resolved_ocr)
            ext_path_obj: Optional[Path] = Path(external_save_path) if external_save_path else None
            if ext_path_obj is None and export_result is not None and getattr(export_result, "primary_path", None):
                ext_path_obj = Path(export_result.primary_path)
            ext_str = str(ext_path_obj) if ext_path_obj is not None else ""

            eff_retain_hdr = self.retain_hdr_sources if retain_hdr_source is None else bool(retain_hdr_source)
            hdr_src_path_str = ""
            has_hdr_src = False
            proj_manifest_path_str = ""
            peak_nits = 80.0

            if scrgb_arr is not None:
                try:
                    stats_hdr = compute_hdr_dynamic_range_stats(scrgb_arr)
                    peak_nits = float(stats_hdr.peak_channel_nits)
                except Exception:
                    peak_nits = 80.0

            if is_update and not (eff_retain_hdr and scrgb_arr is not None):
                with self._connect() as conn:
                    r_prev = conn.execute(
                        "SELECT has_hdr_source, hdr_source_path, project_manifest_path, source_peak_nits FROM captures WHERE capture_id = ?",
                        (capture_id,),
                    ).fetchone()
                    if r_prev is not None and r_prev["has_hdr_source"] and r_prev["hdr_source_path"]:
                        has_hdr_src = True
                        hdr_src_path_str = str(r_prev["hdr_source_path"])
                        proj_manifest_path_str = str(r_prev["project_manifest_path"] or "")
                        peak_nits = float(r_prev["source_peak_nits"] or peak_nits)

            prev_rev = self.get_project_revision(capture_id) if is_update else 0
            eff_proj_rev = max(
                prev_rev + 1,
                int(state_revision or 0),
                self.allocate_revision_token(),
            )
            tm_dict = eff_tm_params.to_dict() if eff_tm_params is not None else ToneMapParameters().to_dict()
            tm_json = json.dumps(tm_dict, sort_keys=True)
            tm_mode = str(tm_dict.get("mode", "sdr_exact_knee"))
            sdr_w_nits = float(tm_dict.get("sdr_white_nits", 203.0))
            mon_id = str(eff_crop_dict.get("monitor_device", "") or "")
            color_sp = SCRGB_COLOR_SPACE_ID if is_hdr_cap else "sRGB"

            thumb_pil = self._generate_thumbnail_pil(pil_rgb)
            try:
                _snapshot_prior("preview", img_path)
                if _atomic_save_pil_png is _DEFAULT_ATOMIC_SAVE_PIL_PNG:
                    file_size = self._safe_write_managed_png("preview", pil_rgb, img_path)
                else:
                    file_size = _atomic_save_pil_png(pil_rgb, img_path)
                written_roles.append(("preview", img_path))

                _snapshot_prior("thumbnail", thumb_path)
                if _atomic_save_pil_png is _DEFAULT_ATOMIC_SAVE_PIL_PNG:
                    self._safe_write_managed_png("thumbnail", thumb_pil, thumb_path)
                else:
                    _atomic_save_pil_png(thumb_pil, thumb_path)
                written_roles.append(("thumbnail", thumb_path))

                if eff_retain_hdr and scrgb_arr is not None:
                    hdr_src_file = self.hdr_sources_dir / f"{capture_id}_source.exr"
                    _snapshot_prior("exr", hdr_src_file)
                    try:
                        self._safe_write_managed_exr(
                            scrgb_arr,
                            hdr_src_file,
                            compression="zip",
                            pixel_type="HALF",
                            white_scale=float(eff_tm_params.white_scale) if eff_tm_params else 2.5,
                            capture_id=capture_id,
                            extra_metadata={
                                "hdr_capture_uid": str(eff_hdr_uid or capture_id),
                                "sdr_white_nits": str(float(eff_tm_params.sdr_white_nits) if eff_tm_params else 203.0),
                            },
                            allow_overwrite=True,
                        )
                        written_roles.append(("exr", hdr_src_file))
                        hdr_src_path_str = str(hdr_src_file)
                        has_hdr_src = True
                    except UnsafeHistoryPathError:
                        raise
                    except Exception as exc:
                        if combined_redact:
                            raise PermanentRedactionPersistenceError(
                                f"Failed to write redacted HDR OpenEXR source '{hdr_src_file}': {exc}"
                            ) from exc
                        hdr_src_path_str = ""
                        has_hdr_src = False

                if is_hdr_cap and (has_hdr_src or eff_annotations or eff_tm_params is not None):
                    proj_file = self.projects_dir / f"{capture_id}_project.json"
                    _snapshot_prior("manifest", proj_file)
                    rel_hdr = ""
                    if hdr_src_path_str:
                        try:
                            rel_hdr = str(Path(hdr_src_path_str).resolve().relative_to(self.root_dir.resolve()))
                        except Exception:
                            rel_hdr = Path(hdr_src_path_str).name
                    manifest = HdrHistoryProjectManifest(
                        schema_version=HDR_PROJECT_MANIFEST_SCHEMA_VERSION,
                        capture_id=capture_id,
                        hdr_capture_uid=eff_hdr_uid or capture_id,
                        created_at=date_iso,
                        updated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        hdr_source_relpath=rel_hdr,
                        hdr_source_path=hdr_src_path_str,
                        crop_metadata=eff_crop_dict or HdrCropMetadata(crop_x=0, crop_y=0, crop_width=w, crop_height=h, source_full_width=w, source_full_height=h).to_dict(),
                        tone_map_params=tm_dict,
                        annotation_reference_white_nits=eff_ann_white_nits,
                        annotations_snapshot=eff_annotations,
                        variants=[],
                        project_revision=eff_proj_rev,
                        monitor_profile_snapshot=(
                            dict(getattr(hdr_doc, "monitor_profile_snapshot", None) or {})
                            if hdr_doc is not None
                            else {}
                        ),
                    )
                    if _atomic_write_text is _DEFAULT_ATOMIC_WRITE_TEXT:
                        self._safe_write_managed_text("manifest", manifest.to_json(), proj_file)
                    else:
                        self._confine_managed_target_for_io("manifest", proj_file, op_label="record_capture_manifest")
                        _atomic_write_text(manifest.to_json(), proj_file)
                    written_roles.append(("manifest", proj_file))
                    proj_manifest_path_str = str(proj_file)
            except BaseException:
                _rollback_record_capture_files("file_write_err")
                raise

            try:
                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO captures (
                            capture_id, timestamp_utc, date_iso, image_path, thumbnail_path,
                            external_save_path, width, height, file_size_bytes, favorite,
                            title, ocr_available, ocr_text, capture_mode, schema_version,
                            is_hdr_capture, has_hdr_source, hdr_source_path, project_manifest_path,
                            hdr_capture_uid, tone_map_mode, tone_map_params_json,
                            source_peak_nits, sdr_white_nits, monitor_id, color_space, project_revision
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(capture_id) DO UPDATE SET
                            image_path = excluded.image_path,
                            thumbnail_path = excluded.thumbnail_path,
                            external_save_path = CASE WHEN excluded.external_save_path != '' THEN excluded.external_save_path ELSE captures.external_save_path END,
                            width = excluded.width,
                            height = excluded.height,
                            file_size_bytes = excluded.file_size_bytes,
                            favorite = excluded.favorite,
                            title = CASE WHEN excluded.title != '' THEN excluded.title ELSE captures.title END,
                            ocr_available = CASE WHEN excluded.ocr_available = 1 THEN 1 ELSE captures.ocr_available END,
                            ocr_text = CASE WHEN excluded.ocr_text != '' THEN excluded.ocr_text ELSE captures.ocr_text END,
                            is_hdr_capture = CASE WHEN excluded.is_hdr_capture = 1 THEN 1 ELSE captures.is_hdr_capture END,
                            has_hdr_source = CASE WHEN excluded.has_hdr_source = 1 THEN 1 ELSE captures.has_hdr_source END,
                            hdr_source_path = CASE WHEN excluded.hdr_source_path != '' THEN excluded.hdr_source_path ELSE captures.hdr_source_path END,
                            project_manifest_path = CASE WHEN excluded.project_manifest_path != '' THEN excluded.project_manifest_path ELSE captures.project_manifest_path END,
                            hdr_capture_uid = CASE WHEN excluded.hdr_capture_uid != '' THEN excluded.hdr_capture_uid ELSE captures.hdr_capture_uid END,
                            tone_map_mode = excluded.tone_map_mode,
                            tone_map_params_json = excluded.tone_map_params_json,
                            source_peak_nits = MAX(captures.source_peak_nits, excluded.source_peak_nits),
                            sdr_white_nits = excluded.sdr_white_nits,
                            monitor_id = CASE WHEN excluded.monitor_id != '' THEN excluded.monitor_id ELSE captures.monitor_id END,
                            color_space = CASE WHEN excluded.is_hdr_capture = 1 THEN excluded.color_space ELSE captures.color_space END,
                            project_revision = MAX(captures.project_revision, excluded.project_revision)
                        """,
                        (
                            capture_id,
                            now_ts,
                            date_iso,
                            str(img_path),
                            str(thumb_path),
                            ext_str,
                            w,
                            h,
                            file_size,
                            1 if favorite else 0,
                            title.strip(),
                            1 if ocr_avail else 0,
                            resolved_ocr if self.enable_ocr_indexing else "",
                            (capture_mode or "region").strip(),
                            HISTORY_SCHEMA_VERSION,
                            1 if is_hdr_cap else 0,
                            1 if has_hdr_src else 0,
                            hdr_src_path_str,
                            proj_manifest_path_str,
                            eff_hdr_uid,
                            tm_mode,
                            tm_json,
                            peak_nits,
                            sdr_w_nits,
                            mon_id,
                            color_sp,
                            eff_proj_rev,
                        ),
                    )

                    if proj_manifest_path_str:
                        conn.execute(
                            """
                            INSERT INTO capture_projects (
                                capture_id, schema_version, hdr_capture_uid, hdr_source_path,
                                project_manifest_path, crop_metadata_json, tone_map_params_json,
                                annotations_json, annotation_white_nits, project_revision, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(capture_id) DO UPDATE SET
                                hdr_source_path = CASE WHEN excluded.hdr_source_path != '' THEN excluded.hdr_source_path ELSE capture_projects.hdr_source_path END,
                                project_manifest_path = excluded.project_manifest_path,
                                crop_metadata_json = excluded.crop_metadata_json,
                                tone_map_params_json = excluded.tone_map_params_json,
                                annotations_json = excluded.annotations_json,
                                annotation_white_nits = excluded.annotation_white_nits,
                                project_revision = MAX(capture_projects.project_revision, excluded.project_revision),
                                updated_at = excluded.updated_at
                            """,
                            (
                                capture_id,
                                HDR_PROJECT_MANIFEST_SCHEMA_VERSION,
                                eff_hdr_uid or capture_id,
                                hdr_src_path_str,
                                proj_manifest_path_str,
                                json.dumps(eff_crop_dict or {}, sort_keys=True),
                                tm_json,
                                json.dumps(eff_annotations),
                                eff_ann_white_nits,
                                eff_proj_rev,
                                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            ),
                        )

                    eff_ann_json = json.dumps(eff_annotations)
                    variant_tm_dict = (
                        variant_tm_params.to_dict()
                        if variant_tm_params is not None
                        else tm_dict
                    )
                    variant_tm_json = json.dumps(variant_tm_dict, sort_keys=True)
                    variant_ann_json = json.dumps(variant_annotations)

                    # Always record the managed SDR preview variant (reflecting editable project preview)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO capture_variants (
                            capture_id, variant_role, format_code, file_path,
                            file_size_bytes, width, height, is_managed, preset_id,
                            tone_map_params_json, annotations_json, annotation_white_nits, created_at
                        ) VALUES (?, 'sdr_png', 'png', ?, ?, ?, ?, 1, '', ?, ?, ?, ?)
                        """,
                        (capture_id, str(img_path), file_size, w, h, tm_json, eff_ann_json, eff_ann_white_nits, date_iso),
                    )

                    # Record any external / Dual Export variants under the SAME capture_id with FROZEN export provenance
                    ext_candidates: List[Tuple[str, str, Path]] = []
                    if export_result is not None:
                        if getattr(export_result, "sdr_png_path", None):
                            ext_candidates.append(("export_sdr_png", "png", Path(export_result.sdr_png_path)))
                        if getattr(export_result, "hdr_exr_path", None):
                            ext_candidates.append(("export_hdr_exr", "exr", Path(export_result.hdr_exr_path)))
                        if getattr(export_result, "hdr_jxr_path", None):
                            ext_candidates.append(("export_hdr_jxr", "jxr", Path(export_result.hdr_jxr_path)))
                    if ext_path_obj is not None and all(ext_path_obj != p for _, _, p in ext_candidates) and ext_path_obj != img_path:
                        suf = ext_path_obj.suffix.lower().lstrip(".") or "png"
                        ext_candidates.append((f"export_{suf}", suf, ext_path_obj))

                    for v_role, v_fmt, v_path in ext_candidates:
                        try:
                            v_sz = int(v_path.stat().st_size) if v_path.is_file() else 0
                        except Exception:
                            v_sz = 0
                        # User-chosen Save-As exports are never store-owned managed assets even if saved under History.
                        v_managed = 0
                        conn.execute(
                            """
                            INSERT INTO capture_variants (
                                capture_id, variant_role, format_code, file_path,
                                file_size_bytes, width, height, is_managed, preset_id,
                                tone_map_params_json, annotations_json, annotation_white_nits, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)
                            ON CONFLICT(capture_id, variant_role, file_path) DO UPDATE SET
                                file_size_bytes = excluded.file_size_bytes,
                                tone_map_params_json = excluded.tone_map_params_json,
                                annotations_json = excluded.annotations_json,
                                annotation_white_nits = excluded.annotation_white_nits,
                                created_at = excluded.created_at
                            """,
                            (
                                capture_id,
                                v_role,
                                v_fmt,
                                str(v_path),
                                v_sz,
                                w,
                                h,
                                v_managed,
                                variant_tm_json,
                                variant_ann_json,
                                variant_ann_white_nits,
                                date_iso,
                            ),
                        )

                    if self._fts5_supported:
                        fname = Path(ext_str or str(img_path)).name
                        conn.execute("DELETE FROM captures_fts WHERE capture_id = ?", (capture_id,))
                        conn.execute(
                            "INSERT INTO captures_fts(capture_id, title, filename, date_iso, ocr_text) VALUES (?, ?, ?, ?, ?)",
                            (capture_id, title.strip(), fname, date_iso, resolved_ocr if self.enable_ocr_indexing else ""),
                        )
                    if rc_tx_intent_registered and rc_tx_id:
                        _committed_tf: Dict[str, Dict[str, Any]] = {}
                        for _w_r, _w_p in written_roles:
                            if _w_r in ("preview", "thumbnail", "exr", "manifest") and _w_p.is_file():
                                _fsha, _fsz = self._file_sha256_and_size(_w_p)
                                _committed_tf[_w_r] = {"final_path": str(_w_p), "path": str(_w_p), "sha256": _fsha, "size": _fsz}
                        conn.execute(
                            "UPDATE project_update_transactions SET status = 'committed', target_files_json = ?, committed_at = ? WHERE tx_id = ?",
                            (json.dumps(_committed_tf, sort_keys=True), datetime.now().strftime("%Y-%m-%d %H:%M:%S"), rc_tx_id),
                        )
                    conn.commit()
                    committed_db = True
                    row_final = conn.execute("SELECT * FROM captures WHERE capture_id = ?", (capture_id,)).fetchone()
                    variants_final = self._load_variants_for_capture(conn, capture_id)
                    entry = self._row_to_entry(row_final, variants=variants_final)
            except BaseException:
                if not locals().get("committed_db", False):
                    _rollback_record_capture_files("sqlite_err")
                raise
            if rc_tx_intent_registered and rc_tx_id:
                _cleanup_rc_tx_artifacts()
            self._project_update_seq[capture_id] = eff_proj_rev
            self._set_cached_thumb(capture_id, thumb_pil)

            if proj_manifest_path_str:
                self._sync_project_manifest_variants(capture_id, variants_final)

            self._set_cached_entry(entry)
            self._stats_dirty = True
            self.enforce_retention_limits()
            return entry

    def record_hdr_capture(
        self,
        hdr_doc: Any,
        *,
        image_source: Any = None,
        export_result: Optional[Any] = None,
        external_save_path: Optional[Path | str] = None,
        capture_mode: str = "region",
        title: str = "",
        ocr_text: str = "",
        favorite: bool = False,
        was_saved_or_copied: bool = True,
        was_cancelled: bool = False,
        existing_capture_id: Optional[str] = None,
        retain_hdr_source: Optional[bool] = None,
    ) -> Optional[HistoryEntry]:
        """Dedicated convenience entry point for recording an `HdrCaptureDocument` and its exports as one logical History item."""
        return self.record_capture(
            image_source=image_source,
            capture_mode=capture_mode,
            title=title,
            ocr_text=ocr_text,
            external_save_path=external_save_path,
            favorite=favorite,
            was_saved_or_copied=was_saved_or_copied,
            was_cancelled=was_cancelled,
            hdr_doc=hdr_doc,
            export_result=export_result,
            existing_capture_id=existing_capture_id,
            retain_hdr_source=retain_hdr_source,
        )

    def load_hdr_project_manifest(self, capture_id: str) -> Optional[HdrHistoryProjectManifest]:
        """Load the non-destructive HDR project manifest for `capture_id` from SQLite or JSON on disk."""
        entry = self.get_entry(capture_id)
        if entry is None:
            return None
        if entry.project_manifest_path:
            pm_path = Path(entry.project_manifest_path)
            if pm_path.is_file():
                try:
                    manifest = HdrHistoryProjectManifest.from_json(pm_path.read_text(encoding="utf-8"))
                    if entry.hdr_source_path:
                        manifest.hdr_source_path = entry.hdr_source_path
                    elif manifest.hdr_source_relpath:
                        cand = (self.root_dir / manifest.hdr_source_relpath).resolve()
                        if cand.is_file():
                            manifest.hdr_source_path = str(cand)
                    return manifest
                except Exception:
                    pass
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM capture_projects WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()
            if row is None:
                return None
            try:
                crop_d = json.loads(str(row["crop_metadata_json"] or "{}"))
            except Exception:
                crop_d = {}
            try:
                tm_d = json.loads(str(row["tone_map_params_json"] or "{}"))
            except Exception:
                tm_d = {}
            try:
                ann_l = json.loads(str(row["annotations_json"] or "[]"))
            except Exception:
                ann_l = []
            return HdrHistoryProjectManifest(
                schema_version=int(row["schema_version"] or HDR_PROJECT_MANIFEST_SCHEMA_VERSION),
                capture_id=capture_id,
                hdr_capture_uid=str(row["hdr_capture_uid"] or capture_id),
                created_at=entry.date_iso,
                updated_at=str(row["updated_at"] or entry.date_iso),
                hdr_source_path=str(row["hdr_source_path"] or entry.hdr_source_path),
                crop_metadata=crop_d,
                tone_map_params=tm_d,
                annotation_reference_white_nits=float(row["annotation_white_nits"] or 203.0),
                annotations_snapshot=ann_l,
                variants=[v.to_dict() for v in entry.variants],
                project_revision=max(1, int(row["project_revision"] if "project_revision" in row.keys() and row["project_revision"] else entry.project_revision)),
            )

    def load_hdr_capture_document(self, capture_id: str) -> Any:
        """
        Reconstruct a live `HdrCaptureDocument` from a History entry's retained `.exr` HDR source,
        `ToneMapParameters` recipe, crop metadata, and editable annotations.
        Raises `SdrSourceCannotExportHdrError` if the entry is SDR-only or its HDR source was cleaned up,
        and `FileNotFoundError` if a referenced `.exr` file was deleted externally on disk.
        """
        from hdrstudio.color_science import SdrSourceCannotExportHdrError
        from hdrstudio.document import HdrCaptureDocument, HdrCropMetadata, HdrSourceBuffer, ToneMapParameters
        from hdrstudio.exr_io import read_openexr_file

        entry = self.get_entry(capture_id)
        if entry is None:
            raise KeyError(f"Unknown History capture_id: {capture_id!r}")
        if not entry.has_hdr_source or not entry.hdr_source_path:
            raise SdrSourceCannotExportHdrError(
                f"Capture '{entry.display_title}' ({capture_id}) is an SDR-only item or had its HDR source cleaned up; "
                "cannot reopen in HDR Studio or perform genuine HDR re-export from an 8-bit SDR PNG."
            )
        src_path = Path(entry.hdr_source_path)
        if not src_path.is_file():
            raise FileNotFoundError(
                f"Retained HDR source file for '{entry.display_title}' is missing on disk: {src_path}"
            )

        decoded = read_openexr_file(src_path)
        manifest = self.load_hdr_project_manifest(capture_id)
        if manifest is not None and manifest.tone_map_params:
            tm_params = ToneMapParameters.from_dict(manifest.tone_map_params)
        else:
            try:
                tm_params = ToneMapParameters.from_dict(json.loads(entry.tone_map_params_json or "{}"))
            except Exception:
                tm_params = ToneMapParameters()

        if manifest is not None and manifest.crop_metadata:
            cm_d = manifest.crop_metadata
            crop_meta = HdrCropMetadata(
                crop_x=int(cm_d.get("crop_x", 0)),
                crop_y=int(cm_d.get("crop_y", 0)),
                crop_width=int(cm_d.get("crop_width", cm_d.get("crop_w", decoded.width))),
                crop_height=int(cm_d.get("crop_height", cm_d.get("crop_h", decoded.height))),
                source_full_width=int(cm_d.get("source_full_width", cm_d.get("full_w", decoded.width))),
                source_full_height=int(cm_d.get("source_full_height", cm_d.get("full_h", decoded.height))),
                monitor_dpi_scale=float(cm_d.get("monitor_dpi_scale", cm_d.get("dpi_scale", 1.0))),
                rotation_degrees=int(cm_d.get("rotation_degrees", 0)),
                monitor_device_name=str(cm_d.get("monitor_device_name", cm_d.get("monitor_device", entry.monitor_id or ""))),
            )
        else:
            crop_meta = HdrCropMetadata(
                crop_x=0,
                crop_y=0,
                crop_width=decoded.width,
                crop_height=decoded.height,
                source_full_width=decoded.width,
                source_full_height=decoded.height,
                monitor_device_name=entry.monitor_id,
            )

        restored_anns: List[Dict[str, Any]] = []
        if manifest is not None and manifest.annotations_snapshot:
            restored_anns = [_serialize_annotation_item(a) for a in manifest.annotations_snapshot]

        ann_white_nits = float(manifest.annotation_reference_white_nits) if manifest is not None else float(tm_params.sdr_white_nits)

        hdr_buf = HdrSourceBuffer(
            decoded.rgb_pixels,
            is_hdr_surface=True,
            target_dtype=np.float16,
        )
        return HdrCaptureDocument(
            capture_id=entry.hdr_capture_uid or entry.capture_id,
            is_genuine_hdr=True,
            hdr_source=hdr_buf,
            crop_metadata=crop_meta,
            tone_map_params=tm_params,
            annotations_snapshot=restored_anns,
            annotation_reference_white_nits=ann_white_nits,
            monitor_profile_snapshot=(
                dict(manifest.monitor_profile_snapshot)
                if (manifest is not None and manifest.monitor_profile_snapshot)
                else None
            ),
            sdr_preview_cache=None,
        )

    def load_restored_annotations(self, capture_id: str, *, strict: bool = False) -> List[Any]:
        """Load and deserialize the saved annotations for `capture_id` into `AnnotationItem` / `_RestoredAnnotationItem` objects."""
        manifest = self.load_hdr_project_manifest(capture_id)
        if manifest is None:
            return []
        return manifest.deserialize_annotations(strict=strict)

    @staticmethod
    def _file_sha256_and_size(path_obj: Path) -> Tuple[str, int]:
        h = hashlib.sha256()
        sz = 0
        with open(path_obj, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
                sz += len(chunk)
        return (h.hexdigest(), sz)

    def _create_verified_file_backup(self, live_path: Path, backup_path: Path) -> Tuple[str, int]:
        """
        Creates a byte-verified `.bak` copy of `live_path` at `backup_path`, flushing and
        calling `os.fsync` on the backup file and verifying matching SHA-256 and byte size.
        """
        orig_sha, orig_size = self._file_sha256_and_size(live_path)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        with open(live_path, "rb") as f_src, open(backup_path, "wb") as f_dst:
            shutil.copyfileobj(f_src, f_dst, length=65536)
            f_dst.flush()
            os.fsync(f_dst.fileno())
        _sync_parent_directory(backup_path.parent)
        bak_sha, bak_size = self._file_sha256_and_size(backup_path)
        if bak_sha != orig_sha or bak_size != orig_size:
            raise OSError(
                f"Backup verification mismatch for '{backup_path}': expected ({orig_sha}, {orig_size}), got ({bak_sha}, {bak_size})"
            )
        return (orig_sha, orig_size)

    def _rel_parts_for_managed_parent(self, parent_dir: Path) -> Tuple[str, ...]:
        p_norm = os.path.normcase(os.path.abspath(str(parent_dir)))
        for role_k in ("preview", "thumbnail", "exr", "manifest", "journal", "receipt"):
            exp_d, rel_parts = self._managed_dir_for_write_role(role_k)
            if os.path.normcase(os.path.abspath(str(exp_d))) == p_norm:
                return rel_parts
        raise UnsafeHistoryPathError(
            f"Directory '{parent_dir}' is not a recognized managed History subdirectory."
        )

    def _stage_and_verify_png_file(self, pil_img: Image.Image, staged_path: Path) -> Tuple[str, int]:
        """
        Stages `pil_img` as PNG to `staged_path` via directory-identity-bound confined I/O
        (POSIX `dir_fd` + `O_NOFOLLOW` + `O_EXCL`; Windows handle-verified identity),
        verifies PNG readback and dimensions, and returns `(sha256_hex, size_bytes)`.
        """
        rel_parts = self._rel_parts_for_managed_parent(staged_path.parent)
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG", optimize=False)
        raw_bytes = buf.getvalue()
        if not raw_bytes:
            raise OSError(f"Encoded PNG buffer for '{staged_path.name}' is empty.")
        try:
            self._safe_write_managed_bytes_in_dir(
                rel_parts,
                staged_path.name,
                raw_bytes,
                suffix=".stg.tmp",
                sync_parent=True,
                op_label="stage_png",
            )
            if not staged_path.is_file() or staged_path.stat().st_size <= 0:
                raise OSError(f"Staged PNG '{staged_path}' is missing or empty after write.")
            with Image.open(str(staged_path)) as im_chk:
                if im_chk.size != pil_img.size:
                    raise OSError(f"Staged PNG '{staged_path}' size {im_chk.size} != expected {pil_img.size}")
            return self._file_sha256_and_size(staged_path)
        except Exception:
            try:
                role_k = "thumbnail" if rel_parts == ("thumbnails",) else "preview"
                self._safe_unlink_managed_file(role_k, staged_path, label="stage_png_abort")
            except Exception:
                pass
            raise

    def _stage_and_verify_manifest_file(
        self,
        manifest_json: str,
        staged_path: Path,
        expected_revision: int,
    ) -> Tuple[str, int]:
        """
        Stages `manifest_json` to `staged_path` via directory-identity-bound confined I/O,
        verifies JSON manifest parsing and `project_revision == expected_revision`, and
        returns `(sha256_hex, size_bytes)`.
        """
        raw_bytes = manifest_json.encode("utf-8")
        try:
            self._safe_write_managed_bytes_in_dir(
                ("projects",),
                staged_path.name,
                raw_bytes,
                suffix=".stg.tmp",
                sync_parent=True,
                op_label="stage_manifest",
            )
            if not staged_path.is_file() or staged_path.stat().st_size <= 0:
                raise OSError(f"Staged manifest '{staged_path}' is missing or empty after write.")
            parsed_m = HdrHistoryProjectManifest.from_json(staged_path.read_text(encoding="utf-8"))
            if parsed_m.project_revision != int(expected_revision):
                raise OSError(
                    f"Staged manifest revision {parsed_m.project_revision} != expected {expected_revision}"
                )
            return self._file_sha256_and_size(staged_path)
        except Exception:
            try:
                self._safe_unlink_managed_file("manifest", staged_path, label="stage_manifest_abort")
            except Exception:
                pass
            raise

    def _write_project_tx_journal(self, journal: ProjectUpdateTransactionJournal) -> None:
        """Durably writes and syncs `journal` to `journal.journal_file_path` via directory-identity-bound confined I/O."""
        jpath = journal.journal_file_path
        if jpath is None:
            return
        self._validate_managed_subdir(("project_tx_journals",), require_exists=False)
        self._resolve_and_confine_managed_path(str(jpath), self.project_tx_journals_dir, label="write_project_tx_journal")
        journal.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        raw_bytes = journal.to_json().encode("utf-8")
        self._safe_write_managed_bytes_in_dir(
            ("project_tx_journals",),
            jpath.name,
            raw_bytes,
            suffix=".jrn.tmp",
            sync_parent=True,
            op_label="write_project_tx_journal",
        )

    def _role_managed_rel_parts(self, role: str) -> Tuple[str, ...]:
        if role == "exr":
            return ("hdr_sources",)
        if role == "preview":
            return ("images",)
        if role == "thumbnail":
            return ("thumbnails",)
        if role == "manifest":
            return ("projects",)
        raise ValueError(f"Unsupported project transaction file role: {role!r}")

    def _role_managed_dir(self, role: str) -> Path:
        if role == "exr":
            return self.hdr_sources_dir
        if role == "preview":
            return self.images_dir
        if role == "thumbnail":
            return self.thumbnails_dir
        if role == "manifest":
            return self.projects_dir
        raise ValueError(f"Unsupported project transaction file role: {role!r}")

    def _managed_rel_parts_for_dir(self, expected_dir: Path) -> Optional[Tuple[str, ...]]:
        mapping = {
            self.hdr_sources_dir: ("hdr_sources",),
            self.images_dir: ("images",),
            self.thumbnails_dir: ("thumbnails",),
            self.projects_dir: ("projects",),
            self.project_tx_journals_dir: ("project_tx_journals",),
            self.quarantined_project_tx_dir: ("project_tx_journals", "quarantine"),
            self.pending_exports_dir: ("pending_exports",),
            self.quarantined_receipts_dir: ("pending_exports", "quarantine"),
        }
        return mapping.get(expected_dir)

    def _validate_managed_subdir(self, expected_rel_parts: Tuple[str, ...], *, require_exists: bool = False) -> Path:
        """
        Validates that `self.root_dir` and every component of a managed History subdirectory below it
        have NO symbolic links, Windows junctions, or Windows reparse points, and resolve strictly inside `self.root_dir`.
        """
        if _is_symlink_or_reparse_point(self.root_dir):
            raise ValueError(
                f"History root directory '{self.root_dir}' is a symlink, junction, or reparse point."
            )
        trusted_root = self.root_dir.resolve(strict=False)
        cur = self.root_dir
        for part in expected_rel_parts:
            cur = cur / part
            if _is_symlink_or_reparse_point(cur):
                raise ValueError(
                    f"Managed History directory '{cur}' is a symlink, junction, or reparse point."
                )
            if cur.exists() and not cur.is_dir():
                raise ValueError(f"Managed History directory '{cur}' exists but is not a directory.")

        if require_exists and not cur.is_dir():
            raise ValueError(f"Managed History directory '{cur}' does not exist.")

        resolved = cur.resolve(strict=False)
        expected_resolved = trusted_root.joinpath(*expected_rel_parts)
        try:
            rel_ok = resolved.is_relative_to(trusted_root)
        except Exception:
            rel_ok = False
        if not rel_ok or os.path.normcase(str(resolved)) != os.path.normcase(str(expected_resolved)):
            raise ValueError(
                f"Managed History directory '{cur}' resolved to '{resolved}', outside expected '{expected_resolved}'."
            )
        try:
            common = os.path.commonpath([os.path.normcase(str(trusted_root)), os.path.normcase(str(resolved))])
            if common != os.path.normcase(str(trusted_root)):
                raise ValueError(f"Managed directory '{resolved}' failed commonpath confinement under '{trusted_root}'.")
        except ValueError as cp_exc:
            raise ValueError(f"Cross-drive or invalid managed directory '{resolved}'") from cp_exc
        return resolved

    def _resolve_and_confine_managed_path(
        self,
        raw_path: str,
        expected_dir: Path,
        *,
        label: str,
    ) -> Path:
        clean_s = _validate_raw_tx_path_string(raw_path, label)
        p = Path(clean_s)
        if not p.is_absolute():
            raise ValueError(f"Relative or non-native path rejected for {label}: {clean_s!r}")

        rel_parts = self._managed_rel_parts_for_dir(expected_dir)
        if rel_parts is not None:
            base_dir = self._validate_managed_subdir(rel_parts)
        else:
            if _is_symlink_or_reparse_point(expected_dir):
                raise ValueError(f"Target directory '{expected_dir}' is a symlink/junction/reparse point for {label}.")
            base_dir = expected_dir.resolve(strict=False)

        # Reject symlink / junction / reparse point at target or at its direct parent
        if _is_symlink_or_reparse_point(p):
            raise ValueError(f"Symlink/junction/reparse-point target rejected for {label}: {clean_s!r}")
        if _is_symlink_or_reparse_point(p.parent):
            raise ValueError(f"Symlink/junction/reparse-point parent directory rejected for {label}: {p.parent!r}")

        trusted_root = self.root_dir.resolve(strict=False)
        for anc in p.parents:
            try:
                anc_res = anc.resolve(strict=False)
                if anc_res != trusted_root and anc_res.is_relative_to(trusted_root):
                    if _is_symlink_or_reparse_point(anc):
                        raise ValueError(
                            f"Symlink/junction/reparse-point ancestor inside History root rejected for {label}: {anc!r}"
                        )
            except ValueError:
                raise
            except OSError:
                pass

        resolved = p.resolve(strict=False)
        try:
            rel_ok = resolved.is_relative_to(base_dir)
        except Exception:
            rel_ok = False
        if not rel_ok or resolved == base_dir or resolved.parent != base_dir:
            raise ValueError(
                f"Path for {label} escapes approved History directory '{base_dir}': {clean_s!r} -> {resolved!r}"
            )
        try:
            common = os.path.commonpath([os.path.normcase(str(base_dir)), os.path.normcase(str(resolved))])
            if common != os.path.normcase(str(base_dir)):
                raise ValueError(f"Case-normalized path confinement failed for {label}: {resolved!r}")
        except ValueError as cp_exc:
            raise ValueError(f"Cross-drive or invalid path confinement for {label}: {resolved!r}") from cp_exc
        return resolved

    def _allowed_managed_live_paths_for_role(self, capture_id: str, role: str) -> Set[Path]:
        base_dir = self._role_managed_dir(role)
        if role == "exr":
            canonical = (self.hdr_sources_dir / f"{capture_id}_source.exr").resolve(strict=False)
            col = "hdr_source_path"
        elif role == "preview":
            canonical = (self.images_dir / f"{capture_id}.png").resolve(strict=False)
            col = "image_path"
        elif role == "thumbnail":
            canonical = (self.thumbnails_dir / f"{capture_id}_thumb.png").resolve(strict=False)
            col = "thumbnail_path"
        elif role == "manifest":
            canonical = (self.projects_dir / f"{capture_id}_project.json").resolve(strict=False)
            col = "project_manifest_path"
        else:
            raise ValueError(f"Unsupported role: {role!r}")

        allowed: Set[Path] = {canonical}
        rconn: Optional[sqlite3.Connection] = None
        try:
            rconn = sqlite3.connect(str(self.db_path), timeout=5.0)
            rconn.row_factory = sqlite3.Row
            row = rconn.execute(f'SELECT "{col}" FROM captures WHERE capture_id = ?', (capture_id,)).fetchone()
            if row is not None and row[col]:
                try:
                    db_p = self._resolve_and_confine_managed_path(
                        str(row[col]),
                        base_dir,
                        label=f"db.captures.{col}",
                    )
                    allowed.add(db_p)
                except ValueError:
                    pass
        except Exception:
            pass
        finally:
            if rconn is not None:
                rconn.close()
        return allowed

    def _validate_tx_aux_filename(
        self,
        role: str,
        target_path: Path,
        aux_path: Path,
        tx_id: str,
        *,
        kind: str,
    ) -> None:
        if aux_path.parent != target_path.parent:
            raise ValueError(
                f"Transaction {kind} file '{aux_path}' is not in the same directory as target '{target_path}'."
            )
        if kind == "backup":
            expected_names = {f".{target_path.name}.tx_{tx_id}.bak"}
            if role == "exr":
                expected_names.add(f".{target_path.stem}_redact_rollback_{tx_id}.bak")
            if aux_path.name not in expected_names:
                raise ValueError(
                    f"Backup filename '{aux_path.name}' does not match expected generated pattern for role={role!r}, tx={tx_id!r}."
                )
        elif kind == "staged":
            if role == "exr":
                expected_name = f".{target_path.stem}_redact_staged_{tx_id}.exr"
            elif role == "preview":
                expected_name = f".{target_path.stem}_preview_staged_{tx_id}.png"
            elif role == "thumbnail":
                expected_name = f".{target_path.stem}_thumb_staged_{tx_id}.png"
            elif role == "manifest":
                expected_name = f".{target_path.stem}_manifest_staged_{tx_id}.json"
            else:
                raise ValueError(f"Unsupported role for staged filename validation: {role!r}")
            if aux_path.name != expected_name:
                raise ValueError(
                    f"Staged filename '{aux_path.name}' != expected '{expected_name}' for role={role!r}, tx={tx_id!r}."
                )
        else:
            raise ValueError(f"Unknown aux file kind: {kind!r}")

    def _validate_project_tx_journal_paths(
        self,
        journal: ProjectUpdateTransactionJournal,
        journal_file_path: Optional[Path] = None,
    ) -> None:
        """
        Store-aware validation of a parsed `ProjectUpdateTransactionJournal` before any recovery side effect:
          1. Confines `journal_file_path` to `self.project_tx_journals_dir` and verifies exact filename
             `project_tx_{capture_id}_{tx_id}.json`.
          2. Whitelists roles (`exr`, `preview`, `thumbnail`, `manifest`) in both `prior_files` and `staged_files`.
          3. Confines every live, final, staged, and backup path to its approved managed History subdirectory
             (rejecting external paths, UNC/device paths, traversal, and symlink/reparse-point escapes).
          4. Verifies every live/final path matches the canonical managed target for `(capture_id, role)` and
             that `staged_files[role].final_path == prior_files[role].path` when both exist.
          5. Verifies `backup_path` and `staged_path` match generated transaction-ID filenames in the same directory.
          6. Validates `prior_sqlite` keys and row structures against the fixed History SQLite schema.
        """
        jpath = journal_file_path or journal.journal_file_path
        if jpath is not None:
            resolved_j = self._resolve_and_confine_managed_path(
                str(jpath),
                self.project_tx_journals_dir,
                label="journal_file_path",
            )
            expected_jname = f"project_tx_{journal.capture_id}_{journal.tx_id}.json"
            if resolved_j.name != expected_jname:
                raise ValueError(
                    f"Journal filename '{resolved_j.name}' does not match embedded identity '{expected_jname}'."
                )

        prior_resolved: Dict[str, Path] = {}
        for role, f_info in (journal.prior_files or {}).items():
            if role not in ALLOWED_PROJECT_TX_ROLES:
                raise ValueError(f"Disallowed prior_files role: {role!r}")
            role_dir = self._role_managed_dir(role)
            live_res = self._resolve_and_confine_managed_path(
                str(f_info.get("path", "")),
                role_dir,
                label=f"prior_files[{role!r}].path",
            )
            allowed_targets = self._allowed_managed_live_paths_for_role(journal.capture_id, role)
            if live_res not in allowed_targets:
                raise ValueError(
                    f"prior_files[{role!r}].path '{live_res}' does not match canonical managed target for capture '{journal.capture_id}'."
                )
            prior_resolved[role] = live_res
            bak_s = str(f_info.get("backup_path", "") or "").strip()
            if bak_s:
                bak_res = self._resolve_and_confine_managed_path(
                    bak_s,
                    role_dir,
                    label=f"prior_files[{role!r}].backup_path",
                )
                self._validate_tx_aux_filename(role, live_res, bak_res, journal.tx_id, kind="backup")

        for role, s_info in (journal.staged_files or {}).items():
            if role not in ALLOWED_PROJECT_TX_ROLES:
                raise ValueError(f"Disallowed staged_files role: {role!r}")
            role_dir = self._role_managed_dir(role)
            final_res = self._resolve_and_confine_managed_path(
                str(s_info.get("final_path", "")),
                role_dir,
                label=f"staged_files[{role!r}].final_path",
            )
            allowed_targets = self._allowed_managed_live_paths_for_role(journal.capture_id, role)
            if final_res not in allowed_targets:
                raise ValueError(
                    f"staged_files[{role!r}].final_path '{final_res}' does not match canonical managed target for capture '{journal.capture_id}'."
                )
            if role in prior_resolved and final_res != prior_resolved[role]:
                raise ValueError(
                    f"Mismatched path for role {role!r}: prior_files={prior_resolved[role]} != staged_files={final_res}"
                )
            sp_s = str(s_info.get("staged_path", "") or "").strip()
            if sp_s:
                st_res = self._resolve_and_confine_managed_path(
                    sp_s,
                    role_dir,
                    label=f"staged_files[{role!r}].staged_path",
                )
                self._validate_tx_aux_filename(role, final_res, st_res, journal.tx_id, kind="staged")

        _validate_prior_sqlite_snapshot(
            journal.prior_sqlite,
            journal.capture_id,
            allow_insert_empty=(int(journal.prior_revision) == 0),
        )

    def _safe_unlink_tx_aux_file(
        self,
        raw_path: str,
        *,
        role: str,
        target_path: Path,
        tx_id: str,
        kind: str,
    ) -> None:
        """Re-validates containment and generated filename at point of use before unlinking a `.bak` or staged file."""
        if not raw_path:
            return
        role_dir = self._role_managed_dir(role)
        aux_res = self._resolve_and_confine_managed_path(raw_path, role_dir, label=f"unlink_{kind}[{role!r}]")
        self._validate_tx_aux_filename(role, target_path, aux_res, tx_id, kind=kind)
        aux_res.unlink(missing_ok=True)
        _sync_parent_directory(aux_res.parent)

    def _safe_unlink_journal_file(self, journal_path: Path, *, capture_id: str, tx_id: str) -> None:
        """Re-validates journal confinement, symlink/reparse safety, and exact filename before unlinking."""
        j_res = self._resolve_and_confine_managed_path(
            str(journal_path),
            self.project_tx_journals_dir,
            label="unlink_journal_file",
        )
        expected_jname = f"project_tx_{capture_id}_{tx_id}.json"
        if j_res.name != expected_jname:
            raise ValueError(f"Refusing to unlink journal '{j_res.name}' != expected '{expected_jname}'")
        j_res.unlink(missing_ok=True)
        _sync_parent_directory(j_res.parent)

    def _managed_dir_for_write_role(self, role: str) -> Tuple[Path, Tuple[str, ...]]:
        if role == "preview":
            return (self.images_dir, ("images",))
        if role == "thumbnail":
            return (self.thumbnails_dir, ("thumbnails",))
        if role == "exr":
            return (self.hdr_sources_dir, ("hdr_sources",))
        if role == "manifest":
            return (self.projects_dir, ("projects",))
        if role == "receipt":
            return (self.pending_exports_dir, ("pending_exports",))
        if role == "journal":
            return (self.project_tx_journals_dir, ("project_tx_journals",))
        raise UnsafeHistoryPathError(f"Unsupported managed write role: {role!r}")

    def _confine_managed_target_for_io(self, role: str, dest_path: Path, *, op_label: str) -> Path:
        if self._on_before_managed_write_hook is not None:
            self._on_before_managed_write_hook(op_label, dest_path)
        exp_dir, rel_parts = self._managed_dir_for_write_role(role)
        try:
            self._validate_managed_subdir(rel_parts, require_exists=True)
            return self._resolve_and_confine_managed_path(str(dest_path), exp_dir, label=f"{op_label}[{role}]")
        except ValueError as exc:
            raise UnsafeHistoryPathError(str(exc)) from exc

    @staticmethod
    def _validate_managed_basename(name: str, *, label: str) -> str:
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or "\x00" in name
            or ":" in name
        ):
            raise UnsafeHistoryPathError(f"Unsafe managed filename {name!r} for {label}.")
        if name.endswith(".") or name.endswith(" "):
            raise UnsafeHistoryPathError(f"Trailing dot/space in managed filename {name!r} for {label}.")
        stem_upper = name.split(".", 1)[0].upper()
        if stem_upper in _WINDOWS_RESERVED_DEVICE_NAMES:
            raise UnsafeHistoryPathError(f"Windows reserved device name in managed filename {name!r} for {label}.")
        return name

    @contextmanager
    def _open_verified_managed_dir_fd(self, rel_parts: Tuple[str, ...]) -> Iterator[Tuple[Optional[int], Path]]:
        """
        Opens and verifies the managed directory identity `(st_dev, st_ino)` for `rel_parts`.
        On POSIX, opens an `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` descriptor so all subsequent
        `os.open`, `os.replace`, `os.unlink`, and `os.fsync` calls operate strictly inside the
        verified directory inode, immune to parent directory swaps.
        On Windows (`os.name == 'nt'`), performs `os.lstat` identity and reparse-point preflight
        verification (not a pinned `CreateFileW`/`GetFileInformationByHandle` handle and not POSIX
        `dir_fd`) and yields `(None, verified_dir_path)`.
        """
        self._verify_root_and_db_sidecars_safe()
        try:
            verified_dir = self._validate_managed_subdir(rel_parts, require_exists=True)
        except ValueError as exc:
            raise UnsafeHistoryPathError(str(exc)) from exc

        if os.name != "nt" and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
            dfd = os.open(str(verified_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                st_fd = os.fstat(dfd)
                cur_id = (int(st_fd.st_dev), int(st_fd.st_ino))
                prev_id = self._verified_dir_identities.get(rel_parts)
                if prev_id is not None and prev_id != cur_id:
                    raise UnsafeHistoryPathError(
                        f"Managed directory '{verified_dir}' changed inode/device identity since startup."
                    )
                self._verified_dir_identities[rel_parts] = cur_id
                yield (dfd, verified_dir)
            finally:
                os.close(dfd)
        else:
            st_d = os.lstat(str(verified_dir))
            cur_id = (int(st_d.st_dev), int(st_d.st_ino))
            prev_id = self._verified_dir_identities.get(rel_parts)
            if prev_id is not None and prev_id != cur_id:
                raise UnsafeHistoryPathError(
                    f"Managed directory '{verified_dir}' changed identity since startup."
                )
            self._verified_dir_identities[rel_parts] = cur_id
            yield (None, verified_dir)

    def _safe_write_managed_bytes_in_dir(
        self,
        rel_parts: Tuple[str, ...],
        dest_name: str,
        payload: bytes,
        *,
        suffix: str = ".tmp",
        sync_parent: bool = True,
        op_label: str = "write_managed_bytes",
    ) -> int:
        """
        Directory-identity-bound atomic writer: creates an exclusive temp file handle (`O_EXCL`),
        keeps that descriptor open through write + flush + `os.fsync(fd)` (never closing and
        reopening), verifies the target is not a symlink/reparse point, and atomically publishes
        via `os.replace(..., src_dir_fd=dfd, dst_dir_fd=dfd)` on POSIX.
        """
        self._validate_managed_basename(dest_name, label=op_label)
        tmp_name = f".{Path(dest_name).stem}_{os.getpid()}_{threading.get_ident()}_{secrets.token_hex(4)}{suffix}"
        with self._open_verified_managed_dir_fd(rel_parts) as (dfd, verified_dir):
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            if dfd is not None:
                tfd = os.open(tmp_name, flags, 0o600, dir_fd=dfd)
            else:
                tfd = os.open(str(verified_dir / tmp_name), flags, 0o600)
            try:
                with os.fdopen(tfd, "wb") as fh:
                    fh.write(payload)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError as fs_exc:
                        if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                            raise
                if dfd is not None:
                    # Verify existing target (if any) is not a symlink inside dfd
                    try:
                        st_dst = os.lstat(dest_name, dir_fd=dfd)
                        if stat.S_ISLNK(st_dst.st_mode) or stat.S_ISDIR(st_dst.st_mode):
                            raise UnsafeHistoryPathError(
                                f"Target '{dest_name}' in '{verified_dir}' is a symlink or directory."
                            )
                    except FileNotFoundError:
                        pass
                    os.replace(tmp_name, dest_name, src_dir_fd=dfd, dst_dir_fd=dfd)
                    if sync_parent:
                        try:
                            os.fsync(dfd)
                        except OSError as fs_exc:
                            if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                                raise
                    return int(os.lstat(dest_name, dir_fd=dfd).st_size)
                else:
                    dest_full = verified_dir / dest_name
                    tmp_full = verified_dir / tmp_name
                    if _is_symlink_or_reparse_point(dest_full) or _is_symlink_or_reparse_point(tmp_full):
                        raise UnsafeHistoryPathError(
                            f"Symlink/reparse detected right before replace at '{dest_full}'."
                        )
                    os.replace(str(tmp_full), str(dest_full))
                    if sync_parent:
                        _sync_parent_directory(verified_dir)
                    return int(dest_full.stat().st_size)
            except BaseException:
                try:
                    if dfd is not None:
                        os.unlink(tmp_name, dir_fd=dfd)
                    else:
                        tmp_full = verified_dir / tmp_name
                        if not _is_symlink_or_reparse_point(tmp_full):
                            tmp_full.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

    def _safe_write_managed_png(self, role: str, pil_img: Image.Image, dest_path: Path) -> int:
        """Store-owned confined atomic PNG writer for `images/` (`preview`) and `thumbnails/` (`thumbnail`)."""
        if role not in ("preview", "thumbnail"):
            raise UnsafeHistoryPathError(f"Invalid PNG managed role: {role!r}")
        _exp_dir, rel_parts = self._managed_dir_for_write_role(role)
        dest_res = self._confine_managed_target_for_io(role, dest_path, op_label="write_managed_png")
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG", compress_level=6)
        return self._safe_write_managed_bytes_in_dir(
            rel_parts,
            dest_res.name,
            buf.getvalue(),
            suffix=".tmp.png",
            sync_parent=True,
            op_label="write_managed_png",
        )

    def _safe_write_managed_text(self, role: str, content: str, dest_path: Path, *, sync_parent: bool = True) -> int:
        """Store-owned confined atomic text writer for `projects/` (`manifest`), `pending_exports/` (`receipt`), and `project_tx_journals/` (`journal`)."""
        if role not in ("manifest", "receipt", "journal"):
            raise UnsafeHistoryPathError(f"Invalid text managed role: {role!r}")
        _exp_dir, rel_parts = self._managed_dir_for_write_role(role)
        dest_res = self._confine_managed_target_for_io(role, dest_path, op_label="write_managed_text")
        return self._safe_write_managed_bytes_in_dir(
            rel_parts,
            dest_res.name,
            content.encode("utf-8"),
            suffix=".tmp",
            sync_parent=sync_parent,
            op_label="write_managed_text",
        )

    def _safe_write_managed_exr(self, scrgb_pixels: Any, dest_path: Path, **exr_kwargs: Any) -> Path:
        """Store-owned confined OpenEXR writer for `hdr_sources/` using staged exclusive publish."""
        from hdrstudio.exr_io import write_openexr_atomic

        dest_res = self._confine_managed_target_for_io("exr", dest_path, op_label="write_managed_exr")
        self._validate_managed_basename(dest_res.name, label="write_managed_exr")
        with self._open_verified_managed_dir_fd(("hdr_sources",)) as (dfd, verified_dir):
            stage_name = f".{dest_res.stem}_{os.getpid()}_{threading.get_ident()}_{secrets.token_hex(4)}.stage.exr"
            stage_path = verified_dir / stage_name
            try:
                write_openexr_atomic(scrgb_pixels, stage_path, **exr_kwargs)
                if dfd is not None:
                    try:
                        st_dst = os.lstat(dest_res.name, dir_fd=dfd)
                        if stat.S_ISLNK(st_dst.st_mode) or stat.S_ISDIR(st_dst.st_mode):
                            raise UnsafeHistoryPathError(
                                f"Target EXR '{dest_res.name}' is a symlink or directory."
                            )
                    except FileNotFoundError:
                        pass
                    st_stg = os.lstat(stage_name, dir_fd=dfd)
                    if stat.S_ISLNK(st_stg.st_mode) or not stat.S_ISREG(st_stg.st_mode):
                        raise UnsafeHistoryPathError(f"Staged EXR '{stage_name}' is not a regular file.")
                    os.replace(stage_name, dest_res.name, src_dir_fd=dfd, dst_dir_fd=dfd)
                    try:
                        os.fsync(dfd)
                    except OSError as fs_exc:
                        if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                            raise
                else:
                    if _is_symlink_or_reparse_point(dest_res) or _is_symlink_or_reparse_point(stage_path):
                        raise UnsafeHistoryPathError(f"Symlink/reparse detected right before EXR replace at '{dest_res}'.")
                    os.replace(str(stage_path), str(dest_res))
                    _sync_parent_directory(verified_dir)
            except BaseException:
                try:
                    if dfd is not None:
                        os.unlink(stage_name, dir_fd=dfd)
                    elif stage_path.exists() and not _is_symlink_or_reparse_point(stage_path):
                        stage_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        return dest_res

    def _safe_unlink_managed_file(self, role_or_rel_parts: Any, target_path: Path, *, label: str) -> bool:
        """
        Point-of-use directory-identity-bound unlink for any History-managed file.
        Returns True if a file was unlinked, False if it was already absent.
        Raises `UnsafeHistoryPathError` on any confinement/symlink/reparse violation and
        propagates ordinary `OSError`/`PermissionError` to the caller.
        """
        if self._on_before_managed_write_hook is not None:
            self._on_before_managed_write_hook(label, target_path)
        if isinstance(role_or_rel_parts, str):
            exp_dir, rel_parts = self._managed_dir_for_write_role(role_or_rel_parts)
        else:
            rel_parts = tuple(role_or_rel_parts)
            exp_dir = self.root_dir.joinpath(*rel_parts)
        try:
            self._validate_managed_subdir(rel_parts, require_exists=True)
            resolved = self._resolve_and_confine_managed_path(str(target_path), exp_dir, label=label)
        except ValueError as exc:
            raise UnsafeHistoryPathError(str(exc)) from exc
        self._validate_managed_basename(resolved.name, label=label)
        with self._open_verified_managed_dir_fd(rel_parts) as (dfd, verified_dir):
            if dfd is not None:
                try:
                    st_tgt = os.lstat(resolved.name, dir_fd=dfd)
                except FileNotFoundError:
                    return False
                if stat.S_ISLNK(st_tgt.st_mode) or not stat.S_ISREG(st_tgt.st_mode):
                    raise UnsafeHistoryPathError(
                        f"Refusing to unlink non-regular/symlink target '{resolved.name}' in '{verified_dir}' ({label})."
                    )
                os.unlink(resolved.name, dir_fd=dfd)
                try:
                    os.fsync(dfd)
                except OSError as fs_exc:
                    if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                        raise
                return True
            else:
                tgt_full = verified_dir / resolved.name
                if not tgt_full.exists() and not _is_symlink_or_reparse_point(tgt_full):
                    return False
                if _is_symlink_or_reparse_point(tgt_full) or not tgt_full.is_file():
                    raise UnsafeHistoryPathError(
                        f"Refusing to unlink non-regular/reparse target '{tgt_full}' ({label})."
                    )
                tgt_full.unlink()
                _sync_parent_directory(verified_dir)
                return True

    def _capture_exists_in_db(self, capture_id: str) -> bool:
        if not capture_id or not _PROJECT_TX_SAFE_ID_RE.fullmatch(capture_id):
            return False
        rconn: Optional[sqlite3.Connection] = None
        try:
            rconn = sqlite3.connect(str(self.db_path), timeout=5.0)
            row = rconn.execute("SELECT 1 FROM captures WHERE capture_id = ? LIMIT 1", (capture_id,)).fetchone()
            return row is not None
        except Exception:
            return False
        finally:
            if rconn is not None:
                rconn.close()

    def _restore_single_file_from_backup(
        self,
        role: str,
        info: Dict[str, Any],
        *,
        capture_id: str = "",
        tx_id: str = "",
    ) -> None:
        """
        Non-destructively restores a single file (`exr`, `preview`, `thumbnail`, `manifest`)
        to its pre-transaction state from its byte-verified `.bak` backup:
          - Re-validates role, managed directory confinement, symlink safety, and backup filename
            at the point of use before touching disk.
          - NEVER moves or renames `backup_path` into `live_path`.
          - Copies `backup_path` into a new sibling `restore_tmp` file, flushes and calls `os.fsync`,
            verifies `restore_tmp` SHA-256, byte size, and (for `.exr`) OpenEXR decode, and only then
            atomically replaces `live_path` with `restore_tmp`.
          - Retains `backup_path` intact on disk throughout restoration so a failure at any step
            never consumes the only verified backup.
        """
        from hdrstudio.exr_io import read_openexr_file

        if role not in ALLOWED_PROJECT_TX_ROLES:
            raise ValueError(f"Disallowed rollback role: {role!r}")
        role_dir = self._role_managed_dir(role)
        live_path = self._resolve_and_confine_managed_path(
            str(info.get("path", "")),
            role_dir,
            label=f"restore[{role!r}].live_path",
        )
        if capture_id:
            allowed_targets = self._allowed_managed_live_paths_for_role(capture_id, role)
            if live_path not in allowed_targets:
                raise ValueError(
                    f"Refusing to restore non-canonical path '{live_path}' for capture '{capture_id}' role '{role}'."
                )

        existed = bool(info.get("existed", False))
        if not existed:
            if live_path.exists() or _is_symlink_or_reparse_point(live_path):
                self._safe_unlink_managed_file(role, live_path, label="restore_remove_uncommitted")
            return

        exp_sha = str(info.get("sha256", "")).strip().lower()
        exp_size = int(info.get("size", 0) or 0)
        backup_str = str(info.get("backup_path", "") or "").strip()
        if not backup_str:
            raise OSError(f"Missing backup_path for role '{role}' ('{live_path}')")
        backup_path = self._resolve_and_confine_managed_path(
            backup_str,
            role_dir,
            label=f"restore[{role!r}].backup_path",
        )
        if tx_id:
            self._validate_tx_aux_filename(role, live_path, backup_path, tx_id, kind="backup")

        if not backup_path.is_file():
            raise FileNotFoundError(f"Rollback backup missing for role '{role}': '{backup_path}'")

        bak_sha, bak_size = self._file_sha256_and_size(backup_path)
        if exp_sha and (bak_sha != exp_sha or bak_size != exp_size):
            raise OSError(
                f"Rollback backup '{backup_path}' failed integrity check: expected ({exp_sha}, {exp_size}), got ({bak_sha}, {bak_size})"
            )
        if role == "exr":
            dec_bak = read_openexr_file(backup_path, prefer_external_codec=False)
            if dec_bak.width <= 0 or dec_bak.height <= 0:
                raise OSError(f"Rollback backup EXR '{backup_path}' decoded with invalid dimensions.")

        # If live_path already matches the exact pre-transaction SHA-256 and size (e.g. failure occurred before live_path was replaced),
        # verify it directly without modifying backup_path.
        if live_path.is_file():
            try:
                cur_sha, cur_size = self._file_sha256_and_size(live_path)
                if exp_sha and cur_sha == exp_sha and cur_size == exp_size:
                    if role == "exr":
                        dec_live = read_openexr_file(live_path, prefer_external_codec=False)
                        if dec_live.width <= 0 or dec_live.height <= 0:
                            raise OSError("Existing live EXR has invalid dimensions")
                    return
            except Exception:
                pass

        # Copy verified backup_path -> sibling restore_tmp -> fsync -> verify -> os.replace(restore_tmp, live_path)
        restore_tmp = live_path.parent / (
            f".{live_path.name}.restore_tmp_{os.getpid()}_{threading.get_ident()}_{secrets.token_hex(3)}"
        )
        try:
            with open(backup_path, "rb") as f_s, open(restore_tmp, "wb") as f_d:
                shutil.copyfileobj(f_s, f_d, length=65536)
                f_d.flush()
                os.fsync(f_d.fileno())
            tmp_sha, tmp_size = self._file_sha256_and_size(restore_tmp)
            if exp_sha and (tmp_sha != exp_sha or tmp_size != exp_size):
                raise OSError(
                    f"Restore temp '{restore_tmp}' hash/size mismatch: expected ({exp_sha}, {exp_size}), got ({tmp_sha}, {tmp_size})"
                )
            if role == "exr":
                dec_tmp = read_openexr_file(restore_tmp, prefer_external_codec=False)
                if dec_tmp.width <= 0 or dec_tmp.height <= 0:
                    raise OSError(f"Restore temp EXR '{restore_tmp}' decoded with invalid dimensions.")

            os.replace(str(restore_tmp), str(live_path))

            with open(live_path, "rb") as fh_chk:
                try:
                    os.fsync(fh_chk.fileno())
                except OSError as fs_exc:
                    if fs_exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                        raise
            _sync_parent_directory(live_path.parent)
            ver_sha, ver_size = self._file_sha256_and_size(live_path)
            if exp_sha and (ver_sha != exp_sha or ver_size != exp_size):
                raise OSError(
                    f"Restored file '{live_path}' failed post-rollback hash verification: expected ({exp_sha}, {exp_size}), got ({ver_sha}, {ver_size})"
                )
            if role == "exr":
                decoded_rb = read_openexr_file(live_path, prefer_external_codec=False)
                if decoded_rb.width <= 0 or decoded_rb.height <= 0:
                    raise OSError(f"Restored EXR '{live_path}' decoded with invalid dimensions.")
        except Exception:
            try:
                restore_tmp.unlink(missing_ok=True)
            except Exception:
                pass
            raise

    def _has_other_journals_for_capture(self, capture_id: str, *, exclude_tx_id: str = "") -> bool:
        if not self.project_tx_journals_dir.is_dir():
            return False
        for jf in self.project_tx_journals_dir.glob("project_tx_*.json"):
            try:
                d = json.loads(jf.read_text(encoding="utf-8"))
                if isinstance(d, dict) and str(d.get("capture_id", "")) == capture_id:
                    if exclude_tx_id and str(d.get("tx_id", "")) == exclude_tx_id:
                        continue
                    return True
            except Exception:
                if jf.name.startswith(f"project_tx_{capture_id}_"):
                    return True
        return False

    def _rollback_project_transaction_files_and_db(
        self,
        journal: ProjectUpdateTransactionJournal,
        *,
        commit_error: Optional[BaseException] = None,
        is_redaction: bool = False,
    ) -> bool:
        """
        Deterministically rolls back all live files (`exr`, `preview`, `thumbnail`, `manifest`)
        and SQLite rows (`captures`, `capture_projects`, `capture_variants`, `schema_meta.revision_seq`)
        described by `journal`.
        Explicitly closes the SQLite rollback connection in `finally`, retains all `.bak` files
        until every role and SQLite row is verified restored, and raises `ProjectRollbackError`
        (when `commit_error is not None`) if any rollback step fails.
        """
        cid = journal.capture_id
        rollback_errors: List[str] = []
        first_rb_exc: Optional[BaseException] = None

        # Point-of-use confinement & schema re-validation before any file/DB rollback side effect
        try:
            self._validate_project_tx_journal_paths(journal, journal.journal_file_path)
            prior_sql = _validate_prior_sqlite_snapshot(
                journal.prior_sqlite or {},
                cid,
                allow_insert_empty=(int(journal.prior_revision) == 0),
            )
        except Exception as val_exc:
            val_msg = f"ProjectTransactionValidationError({cid}, tx={journal.tx_id}): {type(val_exc).__name__}: {val_exc}"
            self.history_persistence_errors.append(val_msg)
            if commit_error is not None:
                raise ProjectRollbackError(
                    val_msg,
                    commit_error=commit_error,
                    rollback_error=val_exc,
                    capture_id=cid,
                    tx_id=journal.tx_id,
                ) from commit_error
            return False

        # Clean up any leftover staged files safely (validated at point of use)
        for s_role, s_info in (journal.staged_files or {}).items():
            if s_role not in ALLOWED_PROJECT_TX_ROLES or not isinstance(s_info, dict):
                continue
            sp_str = str(s_info.get("staged_path", "") or "").strip()
            fp_str = str(s_info.get("final_path", "") or "").strip()
            if sp_str and fp_str:
                try:
                    fp_res = self._resolve_and_confine_managed_path(
                        fp_str, self._role_managed_dir(s_role), label=f"rb_staged_final[{s_role!r}]"
                    )
                    self._safe_unlink_tx_aux_file(
                        sp_str, role=s_role, target_path=fp_res, tx_id=journal.tx_id, kind="staged"
                    )
                except Exception:
                    pass

        # Restore files in reverse order of publication (manifest, thumbnail, preview, exr)
        for role in ("manifest", "thumbnail", "preview", "exr"):
            f_info = (journal.prior_files or {}).get(role)
            if not isinstance(f_info, dict) or not f_info.get("path"):
                continue
            try:
                self._restore_single_file_from_backup(role, f_info, capture_id=cid, tx_id=journal.tx_id)
            except Exception as rb_exc:
                if first_rb_exc is None:
                    first_rb_exc = rb_exc
                rollback_errors.append(f"{role}({f_info.get('path')}): {type(rb_exc).__name__}: {rb_exc}")

        # Restore SQLite state to validated prior_sqlite snapshot if needed (always explicitly closing rb_conn)
        if prior_sql:
            rb_conn: Optional[sqlite3.Connection] = None
            try:
                rb_conn = sqlite3.connect(str(self.db_path), timeout=10.0)
                rb_conn.row_factory = sqlite3.Row
                with rb_conn:
                    rb_conn.execute("PRAGMA foreign_keys=ON")
                    cap_row = prior_sql.get("captures_row")
                    if cap_row is None and int(journal.prior_revision) == 0:
                        rb_conn.execute("DELETE FROM capture_variants WHERE capture_id = ?", (cid,))
                        rb_conn.execute("DELETE FROM capture_projects WHERE capture_id = ?", (cid,))
                        rb_conn.execute("DELETE FROM captures WHERE capture_id = ?", (cid,))
                        if self._fts5_supported:
                            try:
                                rb_conn.execute("DELETE FROM captures_fts WHERE capture_id = ?", (cid,))
                            except Exception:
                                pass
                    elif isinstance(cap_row, dict) and cap_row:
                        cols = [c for c in sorted(cap_row.keys()) if c in ALLOWED_CAPTURES_COLS]
                        placeholders = ", ".join("?" for _ in cols)
                        col_list = ", ".join(f'"{c}"' for c in cols)
                        update_list = ", ".join(f'"{c}" = excluded."{c}"' for c in cols if c != "capture_id")
                        if update_list:
                            rb_conn.execute(
                                f"INSERT INTO captures ({col_list}) VALUES ({placeholders}) "
                                f"ON CONFLICT(capture_id) DO UPDATE SET {update_list}",
                                tuple(cap_row[c] for c in cols),
                            )
                    cp_row = prior_sql.get("capture_projects_row")
                    if isinstance(cp_row, dict) and cp_row:
                        cols = [c for c in sorted(cp_row.keys()) if c in ALLOWED_CAPTURE_PROJECTS_COLS]
                        placeholders = ", ".join("?" for _ in cols)
                        col_list = ", ".join(f'"{c}"' for c in cols)
                        update_list = ", ".join(f'"{c}" = excluded."{c}"' for c in cols if c != "capture_id")
                        if update_list:
                            rb_conn.execute(
                                f"INSERT INTO capture_projects ({col_list}) VALUES ({placeholders}) "
                                f"ON CONFLICT(capture_id) DO UPDATE SET {update_list}",
                                tuple(cp_row[c] for c in cols),
                            )
                    elif "capture_projects_row" in prior_sql and cp_row is None:
                        rb_conn.execute("DELETE FROM capture_projects WHERE capture_id = ?", (cid,))

                    var_rows = prior_sql.get("capture_variants_rows")
                    if isinstance(var_rows, list):
                        rb_conn.execute("DELETE FROM capture_variants WHERE capture_id = ?", (cid,))
                        for vr in var_rows:
                            if isinstance(vr, dict) and vr:
                                vcols = [
                                    c for c in sorted(vr.keys())
                                    if c in ALLOWED_CAPTURE_VARIANTS_COLS and c != "variant_id"
                                ]
                                if vcols:
                                    vplace = ", ".join("?" for _ in vcols)
                                    vcol_list = ", ".join(f'"{c}"' for c in vcols)
                                    rb_conn.execute(
                                        f"INSERT INTO capture_variants ({vcol_list}) VALUES ({vplace})",
                                        tuple(vr[c] for c in vcols),
                                    )
                    if "revision_seq" in prior_sql and prior_sql["revision_seq"] is not None:
                        rb_conn.execute(
                            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('revision_seq', ?)",
                            (str(int(prior_sql["revision_seq"])),),
                        )
                    if not rollback_errors:
                        rb_conn.execute(
                            "UPDATE project_update_transactions SET status = 'rolled_back' WHERE tx_id = ? AND status != 'committed'",
                            (journal.tx_id,),
                        )
            except Exception as sql_rb_exc:
                if first_rb_exc is None:
                    first_rb_exc = sql_rb_exc
                rollback_errors.append(f"sqlite({cid}): {type(sql_rb_exc).__name__}: {sql_rb_exc}")
            finally:
                if rb_conn is not None:
                    rb_conn.close()

        # Restore in-memory revision counters & invalidate caches
        self._revision_seq = max(1, int(journal.prior_revision_seq or 1))
        if journal.prior_revision > 0:
            self._project_update_seq[cid] = int(journal.prior_revision)
        self._thumb_memory_cache.pop(cid, None)
        self._entry_memory_cache.pop(cid, None)
        self._stats_dirty = True

        if rollback_errors:
            rb_summary = "; ".join(rollback_errors)
            compound_msg = (
                f"ProjectRollbackError({cid}, tx={journal.tx_id}): "
                f"commit_error={type(commit_error).__name__ if commit_error else 'Recovery'}: {commit_error}; "
                f"rollback_errors=[{rb_summary}]"
            )
            journal.phase = "rollback_failed"
            journal.last_error = compound_msg
            try:
                self._write_project_tx_journal(journal)
            except Exception:
                pass
            self.unresolved_project_transactions[cid] = compound_msg
            self.history_persistence_errors.append(compound_msg)
            if commit_error is not None:
                raise ProjectRollbackError(
                    compound_msg,
                    commit_error=commit_error,
                    rollback_error=first_rb_exc,
                    capture_id=cid,
                    tx_id=journal.tx_id,
                ) from commit_error
            return False

        # All files and SQLite rows verified restored! Now safely delete validated .bak files and journal.
        for role, f_info in (journal.prior_files or {}).items():
            if role not in ALLOWED_PROJECT_TX_ROLES or not isinstance(f_info, dict):
                continue
            bak_s = str(f_info.get("backup_path", "") or "").strip()
            live_s = str(f_info.get("path", "") or "").strip()
            if bak_s and live_s:
                try:
                    live_res = self._resolve_and_confine_managed_path(
                        live_s, self._role_managed_dir(role), label=f"rb_cleanup_live[{role!r}]"
                    )
                    self._safe_unlink_tx_aux_file(
                        bak_s, role=role, target_path=live_res, tx_id=journal.tx_id, kind="backup"
                    )
                except Exception:
                    pass
        if journal.journal_file_path is not None:
            try:
                self._safe_unlink_journal_file(journal.journal_file_path, capture_id=cid, tx_id=journal.tx_id)
            except Exception as j_un_exc:
                self.history_persistence_errors.append(
                    f"ProjectTransactionCleanupPending({cid}, tx={journal.tx_id}): Journal cleanup failed: {j_un_exc}"
                )
        if not self._has_other_journals_for_capture(cid, exclude_tx_id=journal.tx_id):
            self.unresolved_project_transactions.pop(cid, None)
        return True

    def _quarantine_invalid_project_tx_journal(self, jfile: Path, reason: str) -> Optional[Path]:
        """
        Safely quarantines ONLY the invalid journal file itself into `project_tx_journals/quarantine/`:
          - Rejects symlinks, Windows junctions, and Windows reparse points on `project_tx_journals/`,
            `project_tx_journals/quarantine/`, and `jfile`.
          - Never overwrites an existing quarantine file; generates a unique destination filename.
          - If quarantine cannot be proven safe, leaves `jfile` in place, preserves all other files,
            and records a persistent warning.
        """
        try:
            j_dir_res = self._validate_managed_subdir(("project_tx_journals",), require_exists=True)
            src_res = self._resolve_and_confine_managed_path(
                str(jfile),
                self.project_tx_journals_dir,
                label="quarantine_source_journal",
            )
            if not src_res.is_file() or _is_symlink_or_reparse_point(src_res):
                raise ValueError(f"Quarantine source '{src_res}' is missing or a symlink/reparse point.")

            # Validate quarantine subdir BEFORE mkdir and again AFTER mkdir
            q_dir_res = self._validate_managed_subdir(("project_tx_journals", "quarantine"), require_exists=False)
            if not q_dir_res.exists():
                q_dir_res.mkdir(parents=False, exist_ok=True)
            q_dir_res = self._validate_managed_subdir(("project_tx_journals", "quarantine"), require_exists=True)

            dest: Optional[Path] = None
            for _ in range(16):
                cand = q_dir_res / f"{src_res.stem}.corrupt_{int(time.time() * 1000)}_{secrets.token_hex(4)}{src_res.suffix}"
                if not cand.exists() and not _is_symlink_or_reparse_point(cand):
                    dest = cand
                    break
            if dest is None:
                raise OSError("Could not allocate a unique non-overwriting quarantine filename.")

            # Re-validate both source and destination directories immediately before the move
            self._validate_managed_subdir(("project_tx_journals",), require_exists=True)
            self._validate_managed_subdir(("project_tx_journals", "quarantine"), require_exists=True)
            if _is_symlink_or_reparse_point(src_res) or dest.exists() or _is_symlink_or_reparse_point(dest):
                raise ValueError("Quarantine pre-move safety check failed.")

            os.replace(str(src_res), str(dest))
            _sync_parent_directory(q_dir_res)
            _sync_parent_directory(j_dir_res)
            self.quarantined_project_tx_paths.append(dest)
            return dest
        except Exception as q_exc:
            q_warn = (
                f"QuarantineSafetyError({jfile.name}): Refused unsafe quarantine move ({type(q_exc).__name__}: {q_exc}); "
                f"original journal left in place (reason={reason})."
            )
            self.history_persistence_errors.append(q_warn)
            return None

    def _verify_committed_target_files(
        self,
        expected_files: Dict[str, Dict[str, Any]],
        expected_revision: int,
        *,
        capture_id: str = "",
        tx_id: str = "",
    ) -> Tuple[bool, str]:
        """
        Verifies that every target file in `expected_files` is confined to its approved managed History
        directory, exists on disk, matches its expected SHA-256 and byte size, and (for `.exr` and
        `manifest`) passes format/revision readback.
        """
        from hdrstudio.exr_io import read_openexr_file

        if not expected_files:
            return (False, "Committed transaction marker has empty target_files map.")
        for role, s_info in expected_files.items():
            if role not in ALLOWED_PROJECT_TX_ROLES:
                return (False, f"Disallowed target file role: {role!r}")
            if not isinstance(s_info, dict):
                return (False, f"Invalid target file spec for role '{role}'")
            fp_str = str(s_info.get("final_path", "") or "").strip()
            exp_sha = str(s_info.get("sha256", "") or "").strip().lower()
            exp_sz = int(s_info.get("size", 0) or 0)
            try:
                fp_obj = self._resolve_and_confine_managed_path(
                    fp_str,
                    self._role_managed_dir(role),
                    label=f"verify_committed[{role!r}].final_path",
                )
                if capture_id:
                    allowed_targets = self._allowed_managed_live_paths_for_role(capture_id, role)
                    if fp_obj not in allowed_targets:
                        return (
                            False,
                            f"Committed target path '{fp_obj}' does not match canonical managed target for capture '{capture_id}' role '{role}'.",
                        )
            except ValueError as conf_exc:
                return (False, f"Path confinement failed for committed target role '{role}': {conf_exc}")
            if not fp_obj.is_file():
                return (False, f"Committed target file missing for role '{role}': '{fp_obj}'")
            cur_sha, cur_sz = self._file_sha256_and_size(fp_obj)
            if exp_sha and cur_sha != exp_sha:
                return (
                    False,
                    f"Committed target file SHA-256 mismatch for role '{role}' ('{fp_obj.name}'): "
                    f"expected {exp_sha[:12]}..., got {cur_sha[:12]}...",
                )
            if exp_sz > 0 and cur_sz != exp_sz:
                return (
                    False,
                    f"Committed target file size mismatch for role '{role}' ('{fp_obj.name}'): "
                    f"expected {exp_sz}, got {cur_sz}",
                )
            if role == "exr":
                try:
                    dec_e = read_openexr_file(fp_obj, prefer_external_codec=False)
                    if dec_e.width <= 0 or dec_e.height <= 0:
                        return (False, f"Committed EXR '{fp_obj.name}' decoded with invalid dimensions.")
                except Exception as exc:
                    return (False, f"Committed EXR '{fp_obj.name}' failed decode: {exc}")
            elif role == "manifest":
                try:
                    man_c = HdrHistoryProjectManifest.from_json(fp_obj.read_text(encoding="utf-8"))
                    if expected_revision > 0 and man_c.project_revision < expected_revision:
                        return (
                            False,
                            f"Committed manifest '{fp_obj.name}' project_revision={man_c.project_revision} < expected {expected_revision}",
                        )
                except Exception as exc:
                    return (False, f"Committed manifest '{fp_obj.name}' failed JSON parse: {exc}")
        return (True, "ok")

    def _get_db_only_project_revision(self, capture_id: str) -> int:
        """Returns the persisted `project_revision` for `capture_id` strictly from SQLite tables (`captures` / `capture_projects`)."""
        rev = 0
        rconn: Optional[sqlite3.Connection] = None
        try:
            rconn = sqlite3.connect(str(self.db_path), timeout=10.0)
            rconn.row_factory = sqlite3.Row
            r_cap = rconn.execute(
                "SELECT project_revision FROM captures WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()
            if r_cap is not None:
                rev = max(rev, int(r_cap["project_revision"] or 1))
            r_cp = rconn.execute(
                "SELECT project_revision FROM capture_projects WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()
            if r_cp is not None:
                rev = max(rev, int(r_cp["project_revision"] or 1))
        except Exception:
            pass
        finally:
            if rconn is not None:
                rconn.close()
        return rev

    def _check_capture_has_no_unresolved_project_transaction(self, capture_id: str) -> None:
        """
        Enforces P0-2 write guard at the start of `save_hdr_project_state()`:
        Rejects any new project mutation when `capture_id` is in `self.unresolved_project_transactions`,
        has any outstanding `project_tx_*.json` journal on disk, or has an uncommitted marker in SQLite.
        """
        if capture_id in self.unresolved_project_transactions:
            prev_err = self.unresolved_project_transactions[capture_id]
            msg = (
                f"ProjectTransactionUnresolvedError({capture_id}): Cannot save new project state while an earlier "
                f"project transaction is unresolved ({prev_err}). Run recover_incomplete_project_transactions() first."
            )
            self.history_persistence_errors.append(msg)
            raise ProjectTransactionUnresolvedError(msg)

        if self.project_tx_journals_dir.exists() or _is_symlink_or_reparse_point(self.project_tx_journals_dir):
            try:
                j_dir_safe = self._validate_managed_subdir(("project_tx_journals",), require_exists=True)
            except Exception as dir_exc:
                msg = f"ProjectTransactionUnresolvedError({capture_id}): Unsafe project_tx_journals directory: {dir_exc}"
                self.unresolved_project_transactions[capture_id] = msg
                self.history_persistence_errors.append(msg)
                raise ProjectTransactionUnresolvedError(msg) from dir_exc
            for jfile in sorted(j_dir_safe.glob("project_tx_*.json")):
                matches_cid = jfile.name.startswith(f"project_tx_{capture_id}_")
                j_phase = "unknown"
                j_tx_id = jfile.stem
                try:
                    raw_d = json.loads(jfile.read_text(encoding="utf-8"))
                    if isinstance(raw_d, dict):
                        if str(raw_d.get("capture_id", "")).strip() == capture_id:
                            matches_cid = True
                            j_phase = str(raw_d.get("phase", "unknown"))
                            j_tx_id = str(raw_d.get("tx_id", j_tx_id))
                        else:
                            matches_cid = False
                except Exception:
                    pass
                if matches_cid:
                    msg = (
                        f"ProjectTransactionUnresolvedError({capture_id}): Outstanding project transaction journal "
                        f"'{jfile.name}' (tx={j_tx_id}, phase={j_phase!r}) exists on disk. "
                        f"Run recover_incomplete_project_transactions() before saving new edits."
                    )
                    self.unresolved_project_transactions[capture_id] = msg
                    self.history_persistence_errors.append(msg)
                    raise ProjectTransactionUnresolvedError(msg)

        rconn: Optional[sqlite3.Connection] = None
        try:
            rconn = sqlite3.connect(str(self.db_path), timeout=10.0)
            rconn.row_factory = sqlite3.Row
            row_unres = rconn.execute(
                "SELECT tx_id, status FROM project_update_transactions WHERE capture_id = ? AND status NOT IN ('committed', 'rolled_back') LIMIT 1",
                (capture_id,),
            ).fetchone()
            if row_unres is not None:
                msg = (
                    f"ProjectTransactionUnresolvedError({capture_id}): Unresolved SQLite transaction marker "
                    f"tx={row_unres['tx_id']} (status={row_unres['status']!r})."
                )
                self.unresolved_project_transactions[capture_id] = msg
                self.history_persistence_errors.append(msg)
                raise ProjectTransactionUnresolvedError(msg)
        except ProjectTransactionUnresolvedError:
            raise
        except Exception:
            pass
        finally:
            if rconn is not None:
                rconn.close()

    def _write_cleanup_tx_journal(
        self,
        op_id: str,
        op_kind: str,
        capture_id: str,
        files_meta: List[Dict[str, Any]],
        *,
        expected_project_revision: int = 0,
        manifest_path: str = "",
        phase: str = "pre_db_commit",
    ) -> Path:
        """Durably writes a cleanup/delete transaction journal in `project_tx_journals/` via dir-FD confined I/O."""
        jname = f"cleanup_tx_{capture_id}_{op_id}.json"
        jpath = self.project_tx_journals_dir / jname
        payload = {
            "schema_version": 2,
            "op_id": str(op_id),
            "op_kind": str(op_kind),
            "capture_id": str(capture_id),
            "expected_project_revision": int(expected_project_revision or 0),
            "manifest_path": str(manifest_path or ""),
            "phase": str(phase or "pre_db_commit"),
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "files": list(files_meta),
        }
        self._safe_write_managed_bytes_in_dir(
            ("project_tx_journals",),
            jname,
            json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"),
            suffix=".cjrn.tmp",
            sync_parent=True,
            op_label="write_cleanup_tx_journal",
        )
        return jpath

    def _recover_incomplete_cleanup_transactions(self) -> int:
        """
        Startup recovery for interrupted `cleanup_hdr_source` or `delete_entries` operations.
        Resolves each `cleanup_tx_*.json` journal against authoritative SQLite state and project revision:
          - If `expected_project_revision > 0` and SQLite has advanced to a newer revision, treats
            the journal as stale (superseded) and cleans up only its backup/journal without touching live files.
          - If SQLite did NOT commit the removal, restores every missing live file from its
            verified `.cleanup_<op>.bak` backup before removing the backup and journal.
          - If SQLite DID commit the removal, ensures only hash-matching owned live files are unlinked,
            idempotently completes any pending `cleanup_hdr_source` manifest update (`hdr_source_path=""`),
            and retires the backup and journal only after all steps succeed.
        """
        recovered = 0
        with self._lock:
            if not self.project_tx_journals_dir.exists() or _is_symlink_or_reparse_point(self.project_tx_journals_dir):
                return 0
            try:
                j_dir = self._validate_managed_subdir(("project_tx_journals",), require_exists=True)
            except Exception:
                return 0
            for jfile in sorted(j_dir.glob("cleanup_tx_*.json")):
                try:
                    data = json.loads(jfile.read_text(encoding="utf-8"))
                    op_kind = str(data.get("op_kind") or "")
                    cid = str(data.get("capture_id") or "")
                    exp_rev = int(data.get("expected_project_revision") or 0)
                    j_manifest_path = str(data.get("manifest_path") or "")
                    files_meta = list(data.get("files") or [])
                    if not cid or op_kind not in ("cleanup_hdr_source", "delete_entry"):
                        continue
                    with self._connect() as conn:
                        row = conn.execute(
                            "SELECT capture_id, has_hdr_source, project_manifest_path, project_revision "
                            "FROM captures WHERE capture_id = ?",
                            (cid,),
                        ).fetchone()
                        cp_row = conn.execute(
                            "SELECT project_revision FROM capture_projects WHERE capture_id = ?",
                            (cid,),
                        ).fetchone()
                    cur_rev = 0
                    if row is not None:
                        cur_rev = max(cur_rev, int(row["project_revision"] or 0))
                    if cp_row is not None:
                        cur_rev = max(cur_rev, int(cp_row["project_revision"] or 0))

                    # Revision-authority guard: never let a stale cleanup journal clobber newer revisions.
                    if row is not None and exp_rev > 0 and cur_rev > exp_rev:
                        stale_ok = True
                        for fm in files_meta:
                            role = str(fm.get("role") or "")
                            bak_p = Path(str(fm.get("backup_path") or ""))
                            if role in ("preview", "thumbnail", "exr", "manifest") and bak_p.exists():
                                try:
                                    self._safe_unlink_managed_file(role, bak_p, label="recover_cleanup_stale_bak_rm")
                                except Exception:
                                    stale_ok = False
                        if stale_ok:
                            self._safe_unlink_managed_file("journal", jfile, label="recover_cleanup_stale_jrn_rm")
                            recovered += 1
                        continue

                    if op_kind == "cleanup_hdr_source":
                        db_committed = (row is None) or (not bool(row["has_hdr_source"]))
                    else:
                        db_committed = (row is None)
                    all_ok = True
                    for fm in files_meta:
                        role = str(fm.get("role") or "")
                        live_p = Path(str(fm.get("live_path") or ""))
                        bak_p = Path(str(fm.get("backup_path") or ""))
                        exp_sha = str(fm.get("sha256") or "")
                        exp_sz = int(fm.get("size") or 0)
                        if role not in ("preview", "thumbnail", "exr", "manifest"):
                            continue
                        if not db_committed:
                            if not (live_p.is_file() and hashlib.sha256(live_p.read_bytes()).hexdigest() == exp_sha):
                                if bak_p.is_file():
                                    raw_b = bak_p.read_bytes()
                                    if hashlib.sha256(raw_b).hexdigest() == exp_sha and len(raw_b) == exp_sz:
                                        _ed, _rp = self._managed_dir_for_write_role(role)
                                        self._safe_write_managed_bytes_in_dir(
                                            _rp,
                                            live_p.name,
                                            raw_b,
                                            suffix=".crec.tmp",
                                            sync_parent=True,
                                            op_label="recover_cleanup_restore",
                                        )
                                    else:
                                        all_ok = False
                                else:
                                    all_ok = False
                        else:
                            if live_p.exists() and self._is_owned_managed_file(live_p, role=role, capture_id=cid):
                                try:
                                    should_unlink = True
                                    if exp_sha and live_p.is_file() and not _is_symlink_or_reparse_point(live_p):
                                        if hashlib.sha256(live_p.read_bytes()).hexdigest() != exp_sha:
                                            should_unlink = False
                                    if should_unlink:
                                        self._safe_unlink_managed_file(role, live_p, label="recover_cleanup_finalize")
                                except Exception:
                                    all_ok = False
                        if all_ok and bak_p.exists():
                            try:
                                self._safe_unlink_managed_file(role, bak_p, label="recover_cleanup_bak_rm")
                            except Exception:
                                all_ok = False

                    # Post-commit manifest synchronization for interrupted cleanup_hdr_source
                    if all_ok and op_kind == "cleanup_hdr_source" and db_committed and row is not None:
                        eff_pm_str = j_manifest_path or str(row["project_manifest_path"] or "")
                        if eff_pm_str:
                            pm_p = Path(eff_pm_str)
                            if self._is_owned_managed_file(pm_p, role="manifest", capture_id=cid) and pm_p.is_file():
                                try:
                                    manifest = HdrHistoryProjectManifest.from_json(pm_p.read_text(encoding="utf-8"))
                                    if manifest.hdr_source_path or manifest.hdr_source_relpath:
                                        manifest.hdr_source_path = ""
                                        manifest.hdr_source_relpath = ""
                                        manifest.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                                        self._safe_write_managed_text("manifest", manifest.to_json(), pm_p)
                                except Exception as man_rec_exc:
                                    all_ok = False
                                    self.history_persistence_errors.append(
                                        f"CleanupManifestRecoveryPending({cid}): {man_rec_exc}"
                                    )

                    if all_ok:
                        self._safe_unlink_managed_file("journal", jfile, label="recover_cleanup_jrn_rm")
                        recovered += 1
                except sqlite3.Error as db_exc:
                    self.history_persistence_errors.append(
                        f"CleanupRecoveryDeferred({jfile.name}): {db_exc}"
                    )
                except Exception as rec_exc:
                    self.history_persistence_errors.append(
                        f"CleanupRecoveryError({jfile.name}): {rec_exc}"
                    )
        return recovered

    def _recover_incomplete_project_transactions(self) -> int:
        """
        Startup and manual recovery for `ProjectUpdateTransactionJournal` files in `self.project_tx_journals_dir`:
          1. Consults the authoritative `project_update_transactions` SQLite commit marker table by `tx_id`:
             - If a matching committed marker exists and all live target files match the marker's expected
               SHA-256 and byte size (or a newer committed transaction for the same capture has superseded it),
               finalizes cleanup (unlinks `.bak` and journal files and syncs parent directories) and NEVER
               rolls back the committed transaction—even if the on-disk journal still had `phase="applying"`.
             - If a matching committed marker exists but any live target file is missing or mismatched,
               preserves the journal and `.bak` files, records a persistent unresolved error in
               `self.unresolved_project_transactions[capture_id]`, and refuses to silently claim success.
          2. If no committed marker exists for `tx_id`:
             - Compares `journal.prior_revision` and `journal.target_revision` against the current SQLite
               revision (`cur_db_rev`) and `max_committed_rev`.
             - NEVER rolls back an older or ambiguous journal over a newer committed project revision
               (`cur_db_rev > journal.prior_revision` or `max_committed_rev > journal.prior_revision`);
               preserves `.bak` and journal files and marks the capture unresolved.
             - Otherwise rolls back all files (`exr`, `preview`, `thumbnail`, `manifest`) from byte-verified
               `.bak` backups and restores SQLite rows.
          3. Quarantines malformed journal files without deleting any `.bak` backup files.
        """
        recovered_count = 0
        with self._lock:
            if not self.project_tx_journals_dir.exists() and not _is_symlink_or_reparse_point(self.project_tx_journals_dir):
                return 0
            try:
                j_dir_validated = self._validate_managed_subdir(("project_tx_journals",), require_exists=True)
            except Exception as dir_exc:
                err_dir = (
                    f"ProjectTransactionDirectoryUnsafe: Refusing to enumerate project_tx_journals/ "
                    f"({type(dir_exc).__name__}: {dir_exc})."
                )
                self.history_persistence_errors.append(err_dir)
                return 0

            journals_by_cid: Dict[str, List[ProjectUpdateTransactionJournal]] = {}
            for jfile in sorted(j_dir_validated.glob("project_tx_*.json")):
                parsed_cid_for_warning = ""
                try:
                    raw = jfile.read_text(encoding="utf-8")
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        cand_cid = str(data.get("capture_id", "") or "").strip()
                        if cand_cid and _PROJECT_TX_SAFE_ID_RE.fullmatch(cand_cid):
                            parsed_cid_for_warning = cand_cid
                    journal = ProjectUpdateTransactionJournal.from_dict(data, journal_file_path=jfile)
                    self._validate_project_tx_journal_paths(journal, jfile)
                except sqlite3.Error as db_exc:
                    err_db = (
                        f"ProjectTransactionRecoveryDeferred({parsed_cid_for_warning or jfile.name}): "
                        f"Transient SQLite error while validating journal '{jfile.name}' "
                        f"({type(db_exc).__name__}: {db_exc}); preserving journal and backups for retry."
                    )
                    self.history_persistence_errors.append(err_db)
                    if parsed_cid_for_warning:
                        self.unresolved_project_transactions[parsed_cid_for_warning] = err_db
                    continue
                except Exception as exc:
                    err_s = f"Invalid/unsafe project transaction journal '{jfile.name}': {type(exc).__name__}: {exc}"
                    self.history_persistence_errors.append(err_s)
                    self._quarantine_invalid_project_tx_journal(jfile, err_s)
                    if (
                        parsed_cid_for_warning
                        and jfile.name.startswith(f"project_tx_{parsed_cid_for_warning}_")
                        and self._capture_exists_in_db(parsed_cid_for_warning)
                    ):
                        self.unresolved_project_transactions[parsed_cid_for_warning] = err_s
                    continue
                journals_by_cid.setdefault(journal.capture_id, []).append(journal)

            for cid, cid_journals in journals_by_cid.items():
                # Sort deterministically by (target_revision, prior_revision, created_at, tx_id)
                cid_journals.sort(
                    key=lambda j: (int(j.target_revision), int(j.prior_revision), str(j.created_at), str(j.tx_id))
                )
                cur_db_rev = self._get_db_only_project_revision(cid)
                tx_markers: Dict[str, Dict[str, Any]] = {}
                max_committed_rev = 0
                marker_query_failed = False
                marker_query_error = ""
                rconn: Optional[sqlite3.Connection] = None
                try:
                    self._verify_root_and_db_sidecars_safe()
                    rconn = sqlite3.connect(str(self.db_path), timeout=10.0)
                    rconn.row_factory = sqlite3.Row
                    m_rows = rconn.execute(
                        "SELECT * FROM project_update_transactions WHERE capture_id = ?",
                        (cid,),
                    ).fetchall()
                    for mr in m_rows:
                        md = dict(mr)
                        tx_markers[str(md["tx_id"])] = md
                        if str(md.get("status", "")) == "committed":
                            max_committed_rev = max(max_committed_rev, int(md.get("target_revision", 0) or 0))
                except Exception as mq_exc:
                    marker_query_failed = True
                    marker_query_error = f"{type(mq_exc).__name__}: {mq_exc}"
                finally:
                    if rconn is not None:
                        rconn.close()

                if marker_query_failed:
                    err_mq = (
                        f"ProjectTransactionRecoveryDeferred({cid}): Could not query SQLite transaction "
                        f"markers ({marker_query_error}); preserving all journals and backups for retry."
                    )
                    self.history_persistence_errors.append(err_mq)
                    self.unresolved_project_transactions[cid] = err_mq
                    continue

                cid_had_error = False
                for idx_j, journal in enumerate(cid_journals):
                    jfile = journal.journal_file_path
                    has_newer_journal = any(
                        other.target_revision > journal.target_revision for other in cid_journals[idx_j + 1 :]
                    )
                    marker = tx_markers.get(journal.tx_id)
                    if marker is None:
                        # P0-1 Authenticity Guard: Unregistered / orphan journal with NO matching SQLite intent/commit row.
                        # NEVER execute rollback or touch any referenced file! Quarantine ONLY the journal file itself.
                        err_unreg = (
                            f"UnregisteredProjectTransactionJournal({cid}, tx={journal.tx_id}): "
                            f"Journal '{jfile.name if jfile else journal.tx_id}' has no matching SQLite intent/commit row. "
                            f"Refusing rollback and preserving all live/backup files."
                        )
                        self.history_persistence_errors.append(err_unreg)
                        if jfile is not None:
                            self._quarantine_invalid_project_tx_journal(jfile, err_unreg)
                        if self._capture_exists_in_db(cid):
                            self.unresolved_project_transactions[cid] = err_unreg
                            cid_had_error = True
                        continue

                    marker_status = str(marker.get("status", "") or "").strip()
                    marker_cid = str(marker.get("capture_id", "") or "").strip()
                    marker_sv = int(marker.get("schema_version", 0) or 0)
                    marker_p_rev = int(marker.get("prior_revision", -1))
                    marker_t_rev = int(marker.get("target_revision", -1))
                    marker_plan_sha = str(marker.get("plan_sha256", "") or "").strip().lower()
                    actual_plan_sha = journal.compute_plan_sha256()

                    identity_mismatch = (
                        marker_cid != journal.capture_id
                        or marker_sv != int(journal.schema_version)
                        or marker_p_rev != int(journal.prior_revision)
                        or marker_t_rev != int(journal.target_revision)
                    )
                    # Legacy migration rule: pre-authenticity `committed` rows with empty `plan_sha256`
                    # are accepted ONLY when `target_files_json` is a non-empty JSON dict of expected
                    # live file hashes/sizes (which are verified against live files before cleanup).
                    legacy_committed_valid = False
                    if marker_status == "committed" and not marker_plan_sha:
                        try:
                            _leg_tf = json.loads(str(marker.get("target_files_json") or "{}"))
                            legacy_committed_valid = isinstance(_leg_tf, dict) and len(_leg_tf) > 0
                        except Exception:
                            legacy_committed_valid = False
                    plan_hash_mismatch = (
                        (marker_status in ("applying", "rolled_back") and (not marker_plan_sha or marker_plan_sha != actual_plan_sha))
                        or (marker_status == "committed" and bool(marker_plan_sha) and marker_plan_sha != actual_plan_sha)
                        or (marker_status == "committed" and not marker_plan_sha and not legacy_committed_valid)
                    )
                    if identity_mismatch or plan_hash_mismatch or marker_status not in ("applying", "committed", "rolled_back"):
                        err_tamper = (
                            f"TamperedProjectTransactionJournal({cid}, tx={journal.tx_id}): "
                            f"Journal failed SQLite intent/plan-hash authentication "
                            f"(status={marker_status!r}, identity_mismatch={identity_mismatch}, "
                            f"plan_hash_mismatch={plan_hash_mismatch}). Refusing all file side effects."
                        )
                        self.history_persistence_errors.append(err_tamper)
                        if jfile is not None:
                            self._quarantine_invalid_project_tx_journal(jfile, err_tamper)
                        self.unresolved_project_transactions[cid] = err_tamper
                        cid_had_error = True
                        continue

                    def _cleanup_verified_tx_artifacts(tag: str) -> bool:
                        cleanup_ok = True
                        for s_role, s_info in (journal.staged_files or {}).items():
                            if s_role not in ALLOWED_PROJECT_TX_ROLES or not isinstance(s_info, dict):
                                continue
                            sp_s = str(s_info.get("staged_path", "") or "").strip()
                            fp_s = str(s_info.get("final_path", "") or "").strip()
                            if sp_s and fp_s:
                                try:
                                    fp_res = self._resolve_and_confine_managed_path(
                                        fp_s, self._role_managed_dir(s_role), label=f"{tag}_final[{s_role!r}]"
                                    )
                                    self._safe_unlink_tx_aux_file(
                                        sp_s, role=s_role, target_path=fp_res, tx_id=journal.tx_id, kind="staged"
                                    )
                                except Exception as c_exc:
                                    cleanup_ok = False
                                    self.history_persistence_errors.append(
                                        f"ProjectTransactionCleanupPending({cid}, tx={journal.tx_id}): {tag} staged unlink failed: {c_exc}"
                                    )
                        for f_role, f_info in (journal.prior_files or {}).items():
                            if f_role not in ALLOWED_PROJECT_TX_ROLES or not isinstance(f_info, dict):
                                continue
                            bak_s = str(f_info.get("backup_path", "") or "").strip()
                            live_s = str(f_info.get("path", "") or "").strip()
                            if bak_s and live_s:
                                try:
                                    live_res = self._resolve_and_confine_managed_path(
                                        live_s, self._role_managed_dir(f_role), label=f"{tag}_live[{f_role!r}]"
                                    )
                                    self._safe_unlink_tx_aux_file(
                                        bak_s, role=f_role, target_path=live_res, tx_id=journal.tx_id, kind="backup"
                                    )
                                except Exception as c_exc:
                                    cleanup_ok = False
                                    self.history_persistence_errors.append(
                                        f"ProjectTransactionCleanupPending({cid}, tx={journal.tx_id}): {tag} backup unlink failed: {c_exc}"
                                    )
                        if cleanup_ok and jfile is not None:
                            try:
                                self._safe_unlink_journal_file(jfile, capture_id=cid, tx_id=journal.tx_id)
                            except Exception as c_exc:
                                cleanup_ok = False
                                self.history_persistence_errors.append(
                                    f"ProjectTransactionCleanupPending({cid}, tx={journal.tx_id}): {tag} journal unlink failed: {c_exc}"
                                )
                        return cleanup_ok

                    if marker_status == "committed":
                        marker_rev = int(marker.get("target_revision", journal.target_revision) or journal.target_revision)
                        try:
                            marker_files = json.loads(str(marker.get("target_files_json") or "{}"))
                        except Exception:
                            marker_files = {}
                        eff_target_files = marker_files if (isinstance(marker_files, dict) and marker_files) else journal.staged_files

                        # If a newer committed transaction for cid already superseded this tx_id, clean up this older committed journal
                        if max_committed_rev > marker_rev or cur_db_rev > marker_rev:
                            if _cleanup_verified_tx_artifacts("superseded"):
                                self.recovered_project_transactions.append(journal.tx_id)
                                recovered_count += 1
                            else:
                                self.unresolved_project_transactions[cid] = (
                                    f"ProjectTransactionCleanupPending({cid}, tx={journal.tx_id}): Superseded cleanup incomplete."
                                )
                                cid_had_error = True
                            continue

                        ok_files, files_reason = self._verify_committed_target_files(
                            eff_target_files, marker_rev, capture_id=cid, tx_id=journal.tx_id
                        )
                        if cur_db_rev >= marker_rev and ok_files:
                            if _cleanup_verified_tx_artifacts("committed"):
                                self._project_update_seq[cid] = max(self._project_update_seq.get(cid, 1), cur_db_rev)
                                self._revision_seq = max(self._revision_seq, cur_db_rev)
                                self._entry_memory_cache.pop(cid, None)
                                self._thumb_memory_cache.pop(cid, None)
                                self.recovered_project_transactions.append(journal.tx_id)
                                recovered_count += 1
                            else:
                                self.unresolved_project_transactions[cid] = (
                                    f"ProjectTransactionCleanupPending({cid}, tx={journal.tx_id}): Committed cleanup incomplete."
                                )
                                cid_had_error = True
                            continue
                        else:
                            err_m = (
                                f"ProjectTransactionRecoveryError({cid}, tx={journal.tx_id}): "
                                f"SQLite commit marker exists at rev={marker_rev} (db_rev={cur_db_rev}), "
                                f"but live target files failed verification ({files_reason}). "
                                f"Preserving journal and backups."
                            )
                            journal.phase = "rollback_failed"
                            journal.last_error = err_m
                            try:
                                self._write_project_tx_journal(journal)
                            except Exception:
                                pass
                            self.unresolved_project_transactions[cid] = err_m
                            if err_m not in self.history_persistence_errors:
                                self.history_persistence_errors.append(err_m)
                            cid_had_error = True
                            continue

                    if marker_status == "rolled_back":
                        # Already rolled back and verified previously; do not replay rollback, only finish validated cleanup.
                        if _cleanup_verified_tx_artifacts("rolled_back"):
                            self.recovered_project_transactions.append(journal.tx_id)
                            recovered_count += 1
                        else:
                            self.unresolved_project_transactions[cid] = (
                                f"ProjectTransactionCleanupPending({cid}, tx={journal.tx_id}): Rolled-back cleanup incomplete."
                            )
                            cid_had_error = True
                        continue

                    # Authenticated status == 'applying' intent row:
                    # P0-2 guard: NEVER roll back an older or ambiguous journal over a newer committed revision
                    # or when a newer journal for the same capture exists!
                    if cur_db_rev > journal.prior_revision or max_committed_rev > journal.prior_revision or has_newer_journal:
                        err_m = (
                            f"ProjectTransactionRecoveryError({cid}, tx={journal.tx_id}): "
                            f"Refusing to roll back stale or superseded journal (prior_rev={journal.prior_revision}, "
                            f"target_rev={journal.target_revision}) because capture is at db_rev={cur_db_rev} "
                            f"(max_committed_rev={max_committed_rev}, has_newer_journal={has_newer_journal}). "
                            f"Preserving journal and backups for safe inspection."
                        )
                        journal.phase = "rollback_failed"
                        journal.last_error = err_m
                        try:
                            self._write_project_tx_journal(journal)
                        except Exception:
                            pass
                        self.unresolved_project_transactions[cid] = err_m
                        if err_m not in self.history_persistence_errors:
                            self.history_persistence_errors.append(err_m)
                        cid_had_error = True
                        continue

                    # Authorized to roll back registered 'applying' transaction to journal.prior_revision
                    if self._rollback_project_transaction_files_and_db(journal, commit_error=None):
                        cur_db_rev = self._get_db_only_project_revision(cid)
                        self.recovered_project_transactions.append(journal.tx_id)
                        recovered_count += 1
                    else:
                        cid_had_error = True

                if not cid_had_error and not self._has_other_journals_for_capture(cid):
                    self.unresolved_project_transactions.pop(cid, None)

        return recovered_count

    def recover_incomplete_project_transactions(self) -> int:
        """Public entry point to trigger recovery of any incomplete or rollback-failed project transactions."""
        return self._recover_incomplete_project_transactions()

    def save_hdr_project_state(
        self,
        capture_id: str,
        *,
        tone_map_params: Optional[Any] = None,
        annotations: Optional[Sequence[Any]] = None,
        annotation_white_nits: Optional[float] = None,
        rendered_sdr_preview: Optional[Any] = None,
        export_result: Optional[Any] = None,
        base_project_revision: Optional[int] = None,
        state_revision: Optional[int] = None,
        use_overlay_export_roles: bool = False,
    ) -> Optional[HistoryEntry]:
        """
        Persist updated HDR Studio tone-mapping parameters, editable annotations, SDR preview image,
        and any newly exported variants onto the existing `capture_id` inside one recoverable
        multi-file + SQLite transaction:
          0. Unresolved Transaction Guard (`P0-2`):
             - Refuses any new write with `ProjectTransactionUnresolvedError` if `capture_id` has an
               unresolved project transaction or any outstanding `project_tx_*.json` journal on disk.
          1. Preflight & Validation (`phase="preparing"`):
             - Validates every permanent-redaction annotation (`redact`, `redact_rect`, `redact_brush`)
               via `validate_permanent_redaction_annotations()` (requiring 2D masks and non-zero coverage)
               before any file, revision counter, or SQLite row is touched.
          2. Complete Staged File Generation & Verification (`phase="staging"`):
             - Stages and verifies ALL target files (`exr` when redacting, `preview`, `thumbnail`, and
               `manifest`) in sibling temporary files and computes their SHA-256 and byte sizes before
               writing the journal or modifying any live file.
          3. Byte-Verified Backups & Durable Journal (`phase="applying"`):
             - Creates byte-verified `.bak` backups of every existing live file to be replaced and
               writes a synced `ProjectUpdateTransactionJournal` (`project_tx_journals/`) containing
               both `prior_files` and complete `staged_files` target hashes.
          4. Atomic Live File Publish & Authoritative SQLite Commit Marker (`project_update_transactions`):
             - Replaces live files and commits `captures`, `capture_projects`, `capture_variants`,
               `schema_meta.revision_seq`, and the authoritative `project_update_transactions` row in
               the SAME SQLite transaction.
          5. Restart-Safe Cleanup or Non-Destructive Rollback:
             - On pre-commit failure, rolls back all files via non-destructive `.bak -> restore_tmp -> verify -> os.replace`
               and restores SQLite rows.
             - After SQLite commit, verifies committed target files, updates journal phase to `sqlite_committed`,
               unlinks `.bak` files, and unlinks the journal; any post-commit cleanup interruption is
               finalized on restart via the authoritative `project_update_transactions` SQLite marker.
        """
        from hdrstudio.color_science import tone_map_scrgb_to_srgb
        from hdrstudio.document import ToneMapParameters
        from hdrstudio.export_pipeline import prepare_export_scrgb_pixels
        from hdrstudio.exr_io import read_openexr_file, write_openexr_atomic
        from hdrstudio.hdr_compositor import (
            composite_annotations_linear_scrgb,
            normalize_annotation_tool_and_mode,
            validate_permanent_redaction_annotations,
        )

        with self._lock:
            if capture_id in self._deleted_capture_ids:
                return None
            # P0-2: Block any write while an earlier project transaction for capture_id is unresolved
            self._check_capture_has_no_unresolved_project_transaction(capture_id)

            self._entry_memory_cache.pop(capture_id, None)
            entry = self.get_entry(capture_id)
            if entry is None:
                return None

            current_rev = self.get_project_revision(capture_id)
            prior_rev_seq = self._revision_seq
            is_stale_live_state = False
            if state_revision is not None and int(state_revision) > 0:
                if current_rev >= int(state_revision):
                    is_stale_live_state = True
            elif base_project_revision is not None and int(base_project_revision) > 0:
                if current_rev > int(base_project_revision):
                    is_stale_live_state = True

            if is_stale_live_state:
                tone_map_params = None
                annotations = None
                annotation_white_nits = None
                rendered_sdr_preview = None

            has_live_project_updates = any(
                x is not None
                for x in (tone_map_params, annotations, annotation_white_nits, rendered_sdr_preview)
            )

            manifest = self.load_hdr_project_manifest(capture_id)
            if manifest is None:
                manifest = HdrHistoryProjectManifest(
                    schema_version=HDR_PROJECT_MANIFEST_SCHEMA_VERSION,
                    capture_id=capture_id,
                    hdr_capture_uid=entry.hdr_capture_uid or capture_id,
                    created_at=entry.date_iso,
                    updated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    hdr_source_path=entry.hdr_source_path,
                    project_revision=max(1, current_rev),
                )

            tm_obj = (
                ToneMapParameters.from_dict(manifest.tone_map_params)
                if manifest.tone_map_params
                else ToneMapParameters()
            )
            variant_tm_obj: ToneMapParameters = tm_obj
            variant_anns: List[Dict[str, Any]] = list(manifest.annotations_snapshot or [])
            variant_ann_nits: float = float(manifest.annotation_reference_white_nits)
            if export_result is not None:
                raw_ftm = getattr(export_result, "frozen_tone_map_params", None)
                if isinstance(raw_ftm, ToneMapParameters):
                    variant_tm_obj = raw_ftm.clamped()
                elif isinstance(raw_ftm, dict) and raw_ftm:
                    variant_tm_obj = ToneMapParameters.from_dict(raw_ftm)

                raw_fanns = getattr(export_result, "frozen_annotations_snapshot", None)
                if raw_fanns is not None:
                    variant_anns = [_serialize_annotation_item(a) for a in raw_fanns]

                raw_fnits = getattr(export_result, "frozen_annotation_white_nits", None)
                if raw_fnits is not None:
                    variant_ann_nits = float(raw_fnits)

            if has_live_project_updates:
                # 1. Validate raw input annotations BEFORE serialization strips malformed masks
                raw_redact_inputs = [
                    a for a in (annotations or ())
                    if normalize_annotation_tool_and_mode(a)[0] == "redact"
                ] if annotations is not None else []

                next_tm_dict = dict(manifest.tone_map_params or {})
                if tone_map_params is not None:
                    if isinstance(tone_map_params, ToneMapParameters):
                        next_tm_dict = tone_map_params.clamped().to_dict()
                    elif isinstance(tone_map_params, dict):
                        next_tm_dict = ToneMapParameters.from_dict(tone_map_params).to_dict()

                try:
                    next_anns_snapshot = (
                        [_serialize_annotation_item(a) for a in annotations]
                        if annotations is not None
                        else list(manifest.annotations_snapshot or [])
                    )
                except Exception as ser_exc:
                    if raw_redact_inputs:
                        err_m = f"PermanentRedactionPersistenceError({capture_id}): Invalid redaction annotation payload: {ser_exc}"
                        self.history_persistence_errors.append(err_m)
                        raise PermanentRedactionPersistenceError(err_m) from ser_exc
                    raise

                next_ann_white_nits = (
                    float(annotation_white_nits)
                    if annotation_white_nits is not None
                    else float(manifest.annotation_reference_white_nits)
                )

                tm_obj = (
                    ToneMapParameters.from_dict(next_tm_dict)
                    if next_tm_dict
                    else ToneMapParameters()
                )
                tm_json = json.dumps(tm_obj.to_dict(), sort_keys=True)
                ann_json = json.dumps(next_anns_snapshot or [])

                redact_items = [
                    a for a in (next_anns_snapshot or [])
                    if normalize_annotation_tool_and_mode(a)[0] == "redact"
                ] if annotations is not None else []

                # P0-2: Fail closed if permanent redaction is requested without an available HDR source
                if redact_items or raw_redact_inputs:
                    if not entry.has_hdr_source or not entry.hdr_source_exists or not entry.hdr_source_path:
                        err_m = (
                            f"Cannot apply permanent HDR redaction for capture '{capture_id}': "
                            f"retained HDR source is unavailable or missing at '{entry.hdr_source_path}'."
                        )
                        self.history_persistence_errors.append(err_m)
                        raise PermanentRedactionPersistenceError(err_m)

                tx_id = f"{int(time.time() * 1000)}_{secrets.token_hex(4)}"
                src_exr_target: Optional[Path] = Path(entry.hdr_source_path) if (redact_items and entry.hdr_source_path) else None
                staged_exr: Optional[Path] = (
                    src_exr_target.parent / f".{src_exr_target.stem}_redact_staged_{tx_id}.exr"
                    if src_exr_target is not None
                    else None
                )
                red_scrgb: Optional[np.ndarray] = None

                # Preflight & stage redacted EXR BEFORE mutating any revision counter or live file
                if redact_items and src_exr_target is not None and staged_exr is not None:
                    doc_red = None
                    try:
                        doc_red = self.load_hdr_capture_document(capture_id)
                        cx_doc = float(getattr(doc_red.crop_metadata, "crop_x", 0) or 0)
                        cy_doc = float(getattr(doc_red.crop_metadata, "crop_y", 0) or 0)
                        validate_permanent_redaction_annotations(
                            raw_redact_inputs,
                            int(getattr(doc_red, "width", None) or doc_red.crop_metadata.crop_width),
                            int(getattr(doc_red, "height", None) or doc_red.crop_metadata.crop_height),
                            crop_origin_xy=(cx_doc, cy_doc),
                        )
                        validate_permanent_redaction_annotations(
                            redact_items,
                            int(getattr(doc_red, "width", None) or doc_red.crop_metadata.crop_width),
                            int(getattr(doc_red, "height", None) or doc_red.crop_metadata.crop_height),
                            crop_origin_xy=(cx_doc, cy_doc),
                        )
                        red_scrgb = prepare_export_scrgb_pixels(
                            doc_red,
                            annotations=redact_items,
                            annotation_white_nits=next_ann_white_nits,
                            composite_document_annotations=False,
                        )
                        write_openexr_atomic(
                            red_scrgb,
                            staged_exr,
                            compression="zip",
                            pixel_type="HALF",
                            white_scale=float(tm_obj.white_scale),
                            capture_id=capture_id,
                            extra_metadata={
                                "hdr_capture_uid": str(entry.hdr_capture_uid or capture_id),
                                "sdr_white_nits": str(float(tm_obj.sdr_white_nits)),
                            },
                            verify_after_write=True,
                            allow_overwrite=True,
                        )
                        if not staged_exr.is_file() or staged_exr.stat().st_size <= 0:
                            raise PermanentRedactionPersistenceError(
                                f"Staged redacted OpenEXR '{staged_exr}' was not created on disk."
                            )
                        decoded_staged = read_openexr_file(staged_exr, prefer_external_codec=False)
                        exp_h, exp_w = int(red_scrgb.shape[0]), int(red_scrgb.shape[1])
                        if (decoded_staged.height, decoded_staged.width) != (exp_h, exp_w):
                            raise PermanentRedactionPersistenceError(
                                f"Redacted OpenEXR dimensions ({decoded_staged.width}x{decoded_staged.height}) "
                                f"!= expected ({exp_w}x{exp_h})."
                            )
                        max_red_err = float(
                            np.max(
                                np.abs(
                                    decoded_staged.rgb_pixels.astype(np.float32)
                                    - red_scrgb.astype(np.float32)
                                )
                            )
                        )
                        if max_red_err > 1e-2:
                            raise PermanentRedactionPersistenceError(
                                f"Redacted OpenEXR verification failed: max pixel error {max_red_err:.5f} > 0.01"
                            )
                    except Exception as exc:
                        try:
                            staged_exr.unlink(missing_ok=True)
                        except Exception:
                            pass
                        err_m = f"PermanentRedactionPersistenceError({capture_id}): {type(exc).__name__}: {exc}"
                        self.history_persistence_errors.append(err_m)
                        if isinstance(exc, PermanentRedactionPersistenceError):
                            raise
                        raise PermanentRedactionPersistenceError(err_m) from exc
                    finally:
                        if doc_red is not None:
                            try:
                                doc_red.release()
                            except Exception:
                                pass

                # Render SDR preview image before touching any live file
                project_matches_export = bool(
                    export_result is not None
                    and tm_obj.to_dict() == variant_tm_obj.to_dict()
                    and (next_anns_snapshot or []) == variant_anns
                    and not redact_items
                )
                if rendered_sdr_preview is None:
                    if (
                        project_matches_export
                        and export_result is not None
                        and getattr(export_result, "sdr_png_path", None)
                        and Path(export_result.sdr_png_path).is_file()
                    ):
                        try:
                            with Image.open(str(export_result.sdr_png_path)) as im_exp:
                                rendered_sdr_preview = im_exp.convert("RGB")
                        except Exception:
                            rendered_sdr_preview = None

                    if rendered_sdr_preview is None and red_scrgb is not None:
                        try:
                            non_redact_anns = [
                                a for a in (next_anns_snapshot or [])
                                if normalize_annotation_tool_and_mode(a)[0] != "redact"
                            ]
                            cx_m = float((manifest.crop_metadata or {}).get("crop_x", 0) or 0)
                            cy_m = float((manifest.crop_metadata or {}).get("crop_y", 0) or 0)
                            comp_scrgb = (
                                composite_annotations_linear_scrgb(
                                    red_scrgb,
                                    non_redact_anns,
                                    annotation_white_nits=next_ann_white_nits,
                                    crop_origin_xy=(cx_m, cy_m),
                                )
                                if non_redact_anns
                                else red_scrgb
                            )
                            rendered_sdr_preview = tone_map_scrgb_to_srgb(comp_scrgb, params=tm_obj)
                        except Exception as preview_exc:
                            if redact_items:
                                if staged_exr is not None:
                                    staged_exr.unlink(missing_ok=True)
                                err_m = f"PermanentRedactionPersistenceError({capture_id}): Failed to render redacted SDR preview: {preview_exc}"
                                self.history_persistence_errors.append(err_m)
                                raise PermanentRedactionPersistenceError(err_m) from preview_exc
                            rendered_sdr_preview = None

                    if rendered_sdr_preview is None and entry.hdr_source_exists:
                        doc_tmp = None
                        try:
                            doc_tmp = self.load_hdr_capture_document(capture_id)
                            doc_tmp.tone_map_params = tm_obj
                            doc_tmp.annotations_snapshot = list(next_anns_snapshot or [])
                            doc_tmp.annotation_reference_white_nits = float(next_ann_white_nits)
                            comp_scrgb = prepare_export_scrgb_pixels(
                                doc_tmp,
                                annotations=next_anns_snapshot or (),
                                annotation_white_nits=float(next_ann_white_nits),
                                composite_document_annotations=False,
                            )
                            rendered_sdr_preview = tone_map_scrgb_to_srgb(comp_scrgb, params=tm_obj)
                        except Exception:
                            rendered_sdr_preview = None
                        finally:
                            if doc_tmp is not None:
                                try:
                                    doc_tmp.release()
                                except Exception:
                                    pass

                pil_rgb: Optional[Image.Image] = _to_pil_rgb(rendered_sdr_preview) if rendered_sdr_preview is not None else None
                thumb_pil: Optional[Image.Image] = self._generate_thumbnail_pil(pil_rgb) if pil_rgb is not None else None

                img_path = Path(entry.image_path) if entry.image_path else (self.images_dir / f"{capture_id}.png")
                thumb_path = Path(entry.thumbnail_path) if entry.thumbnail_path else (self.thumbnails_dir / f"{capture_id}_thumb.png")
                proj_file = Path(entry.project_manifest_path) if entry.project_manifest_path else (self.projects_dir / f"{capture_id}_project.json")

                # Snapshot current SQLite rows before any live mutation (explicitly closing snap_conn)
                prior_sqlite: Dict[str, Any] = {"revision_seq": prior_rev_seq}
                variants_for_manifest: List[HistoryVariantInfo] = []
                snap_conn: Optional[sqlite3.Connection] = None
                try:
                    snap_conn = sqlite3.connect(str(self.db_path), timeout=10.0)
                    snap_conn.row_factory = sqlite3.Row
                    r_cap_snap = snap_conn.execute("SELECT * FROM captures WHERE capture_id = ?", (capture_id,)).fetchone()
                    prior_sqlite["captures_row"] = dict(r_cap_snap) if r_cap_snap is not None else None
                    r_cp_snap = snap_conn.execute("SELECT * FROM capture_projects WHERE capture_id = ?", (capture_id,)).fetchone()
                    prior_sqlite["capture_projects_row"] = dict(r_cp_snap) if r_cp_snap is not None else None
                    r_vars_snap = snap_conn.execute("SELECT * FROM capture_variants WHERE capture_id = ? ORDER BY variant_id ASC", (capture_id,)).fetchall()
                    prior_sqlite["capture_variants_rows"] = [dict(r) for r in r_vars_snap]
                    variants_for_manifest = self._load_variants_for_capture(snap_conn, capture_id)
                finally:
                    if snap_conn is not None:
                        snap_conn.close()

                new_rev = max(
                    current_rev + 1,
                    int(state_revision or 0),
                    prior_rev_seq + 1,
                )
                manifest.tone_map_params = next_tm_dict
                manifest.annotations_snapshot = next_anns_snapshot
                manifest.annotation_reference_white_nits = next_ann_white_nits
                manifest.project_revision = new_rev
                manifest.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                # Phase 2 & 3: Stage ALL target output files (EXR, preview, thumbnail, manifest) to sibling temp files,
                # compute their SHA-256 and byte sizes, create byte-verified .bak backups, and write the complete
                # ProjectUpdateTransactionJournal BEFORE replacing any live file!
                prior_files: Dict[str, Dict[str, Any]] = {}
                staged_files: Dict[str, Dict[str, Any]] = {}
                staged_preview: Optional[Path] = (
                    img_path.parent / f".{img_path.stem}_preview_staged_{tx_id}.png"
                    if (pil_rgb is not None and thumb_pil is not None)
                    else None
                )
                staged_thumb: Optional[Path] = (
                    thumb_path.parent / f".{thumb_path.stem}_thumb_staged_{tx_id}.png"
                    if (pil_rgb is not None and thumb_pil is not None)
                    else None
                )
                staged_manifest: Path = proj_file.parent / f".{proj_file.stem}_manifest_staged_{tx_id}.json"

                journal_path = self.project_tx_journals_dir / f"project_tx_{capture_id}_{tx_id}.json"
                journal = ProjectUpdateTransactionJournal(
                    tx_id=tx_id,
                    capture_id=capture_id,
                    phase="applying",
                    target_revision=new_rev,
                    prior_revision=current_rev,
                    prior_revision_seq=prior_rev_seq,
                    prior_files=prior_files,
                    staged_files=staged_files,
                    prior_sqlite=prior_sqlite,
                    created_at=manifest.updated_at,
                    updated_at=manifest.updated_at,
                    journal_file_path=journal_path,
                )

                try:
                    if src_exr_target is not None and staged_exr is not None:
                        redact_backup_path = src_exr_target.parent / f".{src_exr_target.stem}_redact_rollback_{tx_id}.bak"
                        orig_sha, orig_sz = self._create_verified_file_backup(src_exr_target, redact_backup_path)
                        prior_files["exr"] = {
                            "path": str(src_exr_target),
                            "existed": True,
                            "sha256": orig_sha,
                            "size": orig_sz,
                            "backup_path": str(redact_backup_path),
                        }
                        st_sha, st_sz = self._file_sha256_and_size(staged_exr)
                        staged_files["exr"] = {
                            "staged_path": str(staged_exr),
                            "final_path": str(src_exr_target),
                            "sha256": st_sha,
                            "size": st_sz,
                        }

                    if pil_rgb is not None and thumb_pil is not None and staged_preview is not None and staged_thumb is not None:
                        if img_path.is_file():
                            img_bak = img_path.parent / f".{img_path.name}.tx_{tx_id}.bak"
                            p_sha, p_sz = self._create_verified_file_backup(img_path, img_bak)
                            prior_files["preview"] = {
                                "path": str(img_path),
                                "existed": True,
                                "sha256": p_sha,
                                "size": p_sz,
                                "backup_path": str(img_bak),
                            }
                        else:
                            prior_files["preview"] = {
                                "path": str(img_path),
                                "existed": False,
                                "sha256": "",
                                "size": 0,
                                "backup_path": "",
                            }
                        if thumb_path.is_file():
                            th_bak = thumb_path.parent / f".{thumb_path.name}.tx_{tx_id}.bak"
                            t_sha, t_sz = self._create_verified_file_backup(thumb_path, th_bak)
                            prior_files["thumbnail"] = {
                                "path": str(thumb_path),
                                "existed": True,
                                "sha256": t_sha,
                                "size": t_sz,
                                "backup_path": str(th_bak),
                            }
                        else:
                            prior_files["thumbnail"] = {
                                "path": str(thumb_path),
                                "existed": False,
                                "sha256": "",
                                "size": 0,
                                "backup_path": "",
                            }

                        p_st_sha, p_st_sz = self._stage_and_verify_png_file(pil_rgb, staged_preview)
                        t_st_sha, t_st_sz = self._stage_and_verify_png_file(thumb_pil, staged_thumb)
                        staged_files["preview"] = {
                            "staged_path": str(staged_preview),
                            "final_path": str(img_path),
                            "sha256": p_st_sha,
                            "size": p_st_sz,
                        }
                        staged_files["thumbnail"] = {
                            "staged_path": str(staged_thumb),
                            "final_path": str(thumb_path),
                            "sha256": t_st_sha,
                            "size": t_st_sz,
                        }

                    if proj_file.is_file():
                        mf_bak = proj_file.parent / f".{proj_file.name}.tx_{tx_id}.bak"
                        m_sha, m_sz = self._create_verified_file_backup(proj_file, mf_bak)
                        prior_files["manifest"] = {
                            "path": str(proj_file),
                            "existed": True,
                            "sha256": m_sha,
                            "size": m_sz,
                            "backup_path": str(mf_bak),
                        }
                    else:
                        prior_files["manifest"] = {
                            "path": str(proj_file),
                            "existed": False,
                            "sha256": "",
                            "size": 0,
                            "backup_path": "",
                        }

                    eff_fsize_for_var = int(staged_files["preview"]["size"]) if "preview" in staged_files else int(entry.file_size_bytes)
                    updated_var_dicts: List[Dict[str, Any]] = []
                    for v_item in variants_for_manifest:
                        vd = v_item.to_dict()
                        if entry.image_path and v_item.variant_role == "sdr_png" and v_item.file_path == str(entry.image_path):
                            vd["file_size_bytes"] = eff_fsize_for_var
                            vd["tone_map_params_json"] = tm_json
                            vd["annotations_json"] = ann_json
                            vd["annotations_snapshot"] = list(next_anns_snapshot or [])
                            vd["annotation_white_nits"] = float(manifest.annotation_reference_white_nits)
                        updated_var_dicts.append(vd)
                    manifest.variants = updated_var_dicts
                    manifest_json_str = manifest.to_json()
                    m_st_sha, m_st_sz = self._stage_and_verify_manifest_file(manifest_json_str, staged_manifest, new_rev)
                    staged_files["manifest"] = {
                        "staged_path": str(staged_manifest),
                        "final_path": str(proj_file),
                        "sha256": m_st_sha,
                        "size": m_st_sz,
                    }

                    plan_sha256 = journal.compute_plan_sha256()
                    self._write_project_tx_journal(journal)
                    if self._on_before_intent_register_hook is not None:
                        self._on_before_intent_register_hook(journal)
                    with self._connect() as intent_conn:
                        intent_conn.execute(
                            """
                            INSERT OR REPLACE INTO project_update_transactions (
                                tx_id, capture_id, schema_version, target_revision, prior_revision,
                                status, target_files_json, committed_at, plan_sha256
                            ) VALUES (?, ?, ?, ?, ?, 'applying', ?, '', ?)
                            """,
                            (
                                tx_id,
                                capture_id,
                                PROJECT_UPDATE_TX_SCHEMA_VERSION,
                                new_rev,
                                current_rev,
                                json.dumps(staged_files, sort_keys=True),
                                plan_sha256,
                            ),
                        )
                        intent_conn.commit()
                    if self._on_before_live_replace_hook is not None:
                        self._on_before_live_replace_hook(journal)
                except Exception as prep_exc:
                    for s_role, s_info in list(staged_files.items()):
                        sp_s = str(s_info.get("staged_path", "") or "").strip()
                        fp_s = str(s_info.get("final_path", "") or "").strip()
                        if sp_s and fp_s and s_role in ALLOWED_PROJECT_TX_ROLES:
                            try:
                                fp_res = self._resolve_and_confine_managed_path(
                                    fp_s, self._role_managed_dir(s_role), label=f"prep_clean_final[{s_role!r}]"
                                )
                                self._safe_unlink_tx_aux_file(
                                    sp_s, role=s_role, target_path=fp_res, tx_id=tx_id, kind="staged"
                                )
                            except Exception:
                                pass
                    for f_role, f_info in list(prior_files.items()):
                        bak_s = str(f_info.get("backup_path", "") or "").strip()
                        live_s = str(f_info.get("path", "") or "").strip()
                        if bak_s and live_s and f_role in ALLOWED_PROJECT_TX_ROLES:
                            try:
                                live_res = self._resolve_and_confine_managed_path(
                                    live_s, self._role_managed_dir(f_role), label=f"prep_clean_live[{f_role!r}]"
                                )
                                self._safe_unlink_tx_aux_file(
                                    bak_s, role=f_role, target_path=live_res, tx_id=tx_id, kind="backup"
                                )
                            except Exception:
                                pass
                    if journal_path.exists():
                        try:
                            self._safe_unlink_journal_file(journal_path, capture_id=capture_id, tx_id=tx_id)
                        except Exception:
                            pass
                    try:
                        with self._connect() as c_ab:
                            c_ab.execute(
                                "DELETE FROM project_update_transactions WHERE tx_id = ? AND status = 'applying'",
                                (tx_id,),
                            )
                            c_ab.commit()
                    except Exception:
                        pass
                    if redact_items:
                        err_m = f"PermanentRedactionPersistenceError({capture_id}): {type(prep_exc).__name__}: {prep_exc}"
                        self.history_persistence_errors.append(err_m)
                        raise PermanentRedactionPersistenceError(err_m) from prep_exc
                    raise

                # Phase 4: Publish staged files to live paths and commit SQLite + authoritative commit marker
                sql_committed = False
                try:
                    if src_exr_target is not None and staged_exr is not None and red_scrgb is not None:
                        try:
                            self._confine_managed_target_for_io("exr", src_exr_target, op_label="save_project_live_exr")
                            os.replace(str(staged_exr), str(src_exr_target))
                            _sync_parent_directory(src_exr_target.parent)
                            decoded_committed = read_openexr_file(src_exr_target, prefer_external_codec=False)
                            exp_h, exp_w = int(red_scrgb.shape[0]), int(red_scrgb.shape[1])
                            if (decoded_committed.height, decoded_committed.width) != (exp_h, exp_w):
                                raise PermanentRedactionPersistenceError(
                                    "Committed redacted OpenEXR failed post-replace readback verification."
                                )
                        except Exception as exr_rep_exc:
                            err_m = f"PermanentRedactionPersistenceError({capture_id}): {type(exr_rep_exc).__name__}: {exr_rep_exc}"
                            self.history_persistence_errors.append(err_m)
                            if isinstance(exr_rep_exc, PermanentRedactionPersistenceError):
                                raise
                            raise PermanentRedactionPersistenceError(err_m) from exr_rep_exc

                    if pil_rgb is not None and thumb_pil is not None and staged_preview is not None and staged_thumb is not None:
                        if _atomic_save_pil_png is _DEFAULT_ATOMIC_SAVE_PIL_PNG:
                            self._confine_managed_target_for_io("preview", img_path, op_label="save_project_live_preview")
                            os.replace(str(staged_preview), str(img_path))
                            _sync_parent_directory(img_path.parent)
                            self._confine_managed_target_for_io("thumbnail", thumb_path, op_label="save_project_live_thumb")
                            os.replace(str(staged_thumb), str(thumb_path))
                            _sync_parent_directory(thumb_path.parent)
                            fsize = int(staged_files["preview"]["size"])
                        else:
                            fsize = _atomic_save_pil_png(pil_rgb, img_path)
                            staged_preview.unlink(missing_ok=True)
                            _atomic_save_pil_png(thumb_pil, thumb_path)
                            staged_thumb.unlink(missing_ok=True)
                            p_sha_new, p_sz_new = self._file_sha256_and_size(img_path)
                            t_sha_new, t_sz_new = self._file_sha256_and_size(thumb_path)
                            staged_files["preview"]["sha256"] = p_sha_new
                            staged_files["preview"]["size"] = p_sz_new
                            staged_files["thumbnail"]["sha256"] = t_sha_new
                            staged_files["thumbnail"]["size"] = t_sz_new
                    else:
                        fsize = entry.file_size_bytes

                    if _atomic_write_text is _DEFAULT_ATOMIC_WRITE_TEXT:
                        self._confine_managed_target_for_io("manifest", proj_file, op_label="save_project_live_manifest")
                        os.replace(str(staged_manifest), str(proj_file))
                        _sync_parent_directory(proj_file.parent)
                    else:
                        _atomic_write_text(manifest_json_str, proj_file)
                        staged_manifest.unlink(missing_ok=True)
                        m_sha_new, m_sz_new = self._file_sha256_and_size(proj_file)
                        staged_files["manifest"]["sha256"] = m_sha_new
                        staged_files["manifest"]["size"] = m_sz_new

                    target_files_marker_json = json.dumps(staged_files, sort_keys=True)

                    with self._connect() as conn:
                        chk = conn.execute(
                            "SELECT capture_id FROM captures WHERE capture_id = ?",
                            (capture_id,),
                        ).fetchone()
                        if chk is None:
                            self._rollback_project_transaction_files_and_db(journal, commit_error=None)
                            return None
                        conn.execute(
                            """
                            UPDATE captures SET
                                file_size_bytes = ?,
                                project_manifest_path = ?,
                                tone_map_mode = ?,
                                tone_map_params_json = ?,
                                sdr_white_nits = ?,
                                project_revision = ?
                            WHERE capture_id = ?
                            """,
                            (
                                fsize,
                                str(proj_file),
                                tm_obj.mode,
                                tm_json,
                                float(tm_obj.sdr_white_nits),
                                new_rev,
                                capture_id,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT INTO capture_projects (
                                capture_id, schema_version, hdr_capture_uid, hdr_source_path,
                                project_manifest_path, crop_metadata_json, tone_map_params_json,
                                annotations_json, annotation_white_nits, project_revision, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(capture_id) DO UPDATE SET
                                project_manifest_path = excluded.project_manifest_path,
                                tone_map_params_json = excluded.tone_map_params_json,
                                annotations_json = excluded.annotations_json,
                                annotation_white_nits = excluded.annotation_white_nits,
                                project_revision = excluded.project_revision,
                                updated_at = excluded.updated_at
                            """,
                            (
                                capture_id,
                                HDR_PROJECT_MANIFEST_SCHEMA_VERSION,
                                manifest.hdr_capture_uid or capture_id,
                                entry.hdr_source_path,
                                str(proj_file),
                                json.dumps(manifest.crop_metadata or {}, sort_keys=True),
                                tm_json,
                                ann_json,
                                float(manifest.annotation_reference_white_nits),
                                new_rev,
                                manifest.updated_at,
                            ),
                        )
                        if entry.image_path:
                            conn.execute(
                                """
                                UPDATE capture_variants SET
                                    file_size_bytes = ?,
                                    tone_map_params_json = ?,
                                    annotations_json = ?,
                                    annotation_white_nits = ?
                                WHERE capture_id = ? AND variant_role = 'sdr_png' AND file_path = ?
                                """,
                                (
                                    fsize,
                                    tm_json,
                                    ann_json,
                                    float(manifest.annotation_reference_white_nits),
                                    capture_id,
                                    str(entry.image_path),
                                ),
                            )
                        conn.execute(
                            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('revision_seq', ?)",
                            (str(max(prior_rev_seq, new_rev)),),
                        )
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO project_update_transactions (
                                tx_id, capture_id, schema_version, target_revision, prior_revision,
                                status, target_files_json, committed_at, plan_sha256
                            ) VALUES (?, ?, ?, ?, ?, 'committed', ?, ?, ?)
                            """,
                            (
                                tx_id,
                                capture_id,
                                PROJECT_UPDATE_TX_SCHEMA_VERSION,
                                new_rev,
                                current_rev,
                                target_files_marker_json,
                                manifest.updated_at,
                                plan_sha256,
                            ),
                        )
                        conn.commit()
                        sql_committed = True

                    # Authoritative SQLite commit succeeded! Update in-memory caches immediately.
                    self._revision_seq = max(self._revision_seq, new_rev)
                    self._project_update_seq[capture_id] = new_rev
                    if thumb_pil is not None:
                        self._set_cached_thumb(capture_id, thumb_pil)
                    self._entry_memory_cache.pop(capture_id, None)
                    self._stats_dirty = True
                except Exception as commit_exc:
                    if not sql_committed:
                        self._rollback_project_transaction_files_and_db(
                            journal,
                            commit_error=commit_exc,
                            is_redaction=bool(redact_items),
                        )
                        if redact_items and not isinstance(commit_exc, (PermanentRedactionPersistenceError, ProjectRollbackError)):
                            err_m = f"PermanentRedactionPersistenceError({capture_id}): {type(commit_exc).__name__}: {commit_exc}"
                            self.history_persistence_errors.append(err_m)
                            raise PermanentRedactionPersistenceError(err_m) from commit_exc
                    raise

                # Phase 5: Restart-safe post-commit verification and cleanup.
                # NEVER roll back after sql_committed == True; the SQLite commit marker in
                # project_update_transactions is the authoritative proof of commit.
                ok_post, post_reason = self._verify_committed_target_files(staged_files, new_rev, capture_id=capture_id, tx_id=tx_id)
                if not ok_post:
                    err_post = (
                        f"ProjectTransactionError({capture_id}, tx={tx_id}): "
                        f"Post-commit target file verification failed ({post_reason}); preserving journal and backups."
                    )
                    journal.phase = "rollback_failed"
                    journal.last_error = err_post
                    try:
                        self._write_project_tx_journal(journal)
                    except Exception:
                        pass
                    self.unresolved_project_transactions[capture_id] = err_post
                    self.history_persistence_errors.append(err_post)
                    raise ProjectTransactionError(err_post)

                try:
                    if self._on_after_sqlite_commit_hook is not None:
                        self._on_after_sqlite_commit_hook(journal)
                    journal.phase = "sqlite_committed"
                    self._write_project_tx_journal(journal)
                    for f_role, f_info in prior_files.items():
                        bak_s = str(f_info.get("backup_path", "") or "").strip()
                        live_s = str(f_info.get("path", "") or "").strip()
                        if bak_s and live_s:
                            live_res = self._resolve_and_confine_managed_path(
                                live_s,
                                self._role_managed_dir(f_role),
                                label=f"post_commit_live[{f_role!r}]",
                            )
                            self._safe_unlink_tx_aux_file(
                                bak_s,
                                role=f_role,
                                target_path=live_res,
                                tx_id=tx_id,
                                kind="backup",
                            )
                    if journal_path.exists():
                        self._safe_unlink_journal_file(journal_path, capture_id=capture_id, tx_id=tx_id)
                except Exception as cleanup_exc:
                    cleanup_msg = (
                        f"ProjectTransactionCleanupPending({capture_id}, tx={tx_id}): "
                        f"Committed at rev={new_rev}, but post-commit cleanup encountered "
                        f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                    )
                    self.history_persistence_errors.append(cleanup_msg)

            if export_result is not None:
                role_prefix = "export" if use_overlay_export_roles else "reexport"
                if getattr(export_result, "sdr_png_path", None):
                    self.upsert_capture_variant(
                        capture_id,
                        variant_role=f"{role_prefix}_sdr_png",
                        format_code="png",
                        file_path=export_result.sdr_png_path,
                        tone_map_params=variant_tm_obj,
                        annotations=variant_anns,
                        annotation_white_nits=variant_ann_nits,
                    )
                if getattr(export_result, "hdr_exr_path", None):
                    self.upsert_capture_variant(
                        capture_id,
                        variant_role=f"{role_prefix}_hdr_exr",
                        format_code="exr",
                        file_path=export_result.hdr_exr_path,
                        tone_map_params=variant_tm_obj,
                        annotations=variant_anns,
                        annotation_white_nits=variant_ann_nits,
                    )
                if getattr(export_result, "hdr_jxr_path", None):
                    self.upsert_capture_variant(
                        capture_id,
                        variant_role=f"{role_prefix}_hdr_jxr",
                        format_code="jxr",
                        file_path=export_result.hdr_jxr_path,
                        tone_map_params=variant_tm_obj,
                        annotations=variant_anns,
                        annotation_white_nits=variant_ann_nits,
                    )
                if has_live_project_updates and proj_file.is_file():
                    try:
                        m_sha_up, m_sz_up = self._file_sha256_and_size(proj_file)
                        staged_files["manifest"]["sha256"] = m_sha_up
                        staged_files["manifest"]["size"] = m_sz_up
                        with self._connect() as c_up:
                            c_up.execute(
                                "UPDATE project_update_transactions SET target_files_json = ? WHERE tx_id = ?",
                                (json.dumps(staged_files, sort_keys=True), tx_id),
                            )
                            c_up.commit()
                    except Exception:
                        pass
            elif not has_live_project_updates:
                with self._connect() as conn:
                    variants_now = self._load_variants_for_capture(conn, capture_id)
                self._sync_project_manifest_variants(capture_id, variants_now)

            return self.get_entry(capture_id)

    def reopen_in_hdr_studio(
        self,
        capture_id: str,
        *,
        preset_store: Optional[Any] = None,
        monitor_manager: Optional[Any] = None,
        parent: Optional[Any] = None,
    ) -> Any:
        """
        Reopen a History entry with a retained HDR source inside `HdrStudioWindow`.
        Any applied adjustments or new exports automatically update the same History entry,
        even if `HdrStudioWindow` is closed while a background export is still running.
        """
        from hdrstudio.document import HdrCaptureDocument
        from hdrstudio.studio_window import HdrStudioWindow

        doc = self.load_hdr_capture_document(capture_id)
        entry = self.get_entry(capture_id)
        def_dir = str(Path(entry.external_save_path).parent) if (entry and entry.external_save_path) else str(self.root_dir)
        studio = HdrStudioWindow(
            doc,
            preset_store=preset_store,
            monitor_manager=monitor_manager,
            save_dir=def_dir,
            screenshot_prefix=(entry.title or f"Prismwake_{capture_id[:12]}") if entry else "Prismwake",
            parent=parent,
        )
        studio.history_capture_id = capture_id  # type: ignore[attr-defined]
        recorded_export_keys: set = set()
        attempt_contexts: Dict[str, Dict[str, Any]] = {}
        record_cb_lock = threading.Lock()
        last_studio_store_seq = [self.get_project_revision(capture_id)]

        def _on_studio_applied(applied_params: Any, sdr_u8: Any) -> None:
            try:
                self.save_hdr_project_state(
                    capture_id,
                    tone_map_params=applied_params,
                    annotations=studio.document.annotations_snapshot,
                    annotation_white_nits=studio.document.annotation_reference_white_nits,
                    rendered_sdr_preview=sdr_u8,
                )
                last_studio_store_seq[0] = self.get_project_revision(capture_id)
                studio.last_export_status_text = "Project state saved to History"
                if getattr(studio, "_has_qt_gui", False) and not studio.is_disposed and hasattr(studio, "export_status_label"):
                    try:
                        studio.export_status_label.setText(studio.last_export_status_text)
                    except RuntimeError:
                        pass
            except Exception as exc:
                err_msg = f"Failed to save project state to History: {type(exc).__name__}: {exc}"
                studio.last_export_status_text = err_msg
                if err_msg not in studio.history_warnings:
                    studio.history_warnings.append(err_msg)
                if getattr(studio, "_has_qt_gui", False) and not studio.is_disposed and hasattr(studio, "export_status_label"):
                    try:
                        studio.export_status_label.setText(err_msg)
                    except RuntimeError:
                        pass
                raise

        def _on_studio_exported(res: Any) -> None:
            if res is None or not getattr(res, "ok", False) or getattr(res, "cancelled", False):
                return
            exp_key = (
                f"{capture_id}:{getattr(res, 'shared_basename', '')}:"
                f"{'|'.join(str(p) for p in getattr(res, 'saved_paths', ()))}"
            )
            with record_cb_lock:
                if exp_key in recorded_export_keys:
                    res.history_persisted = True
                    res.history_retry_pending = False
                    res.history_persistence_error = ""
                    return

                if capture_id in self._deleted_capture_ids or self.get_entry(capture_id) is None:
                    self.clear_pending_export_receipt(exp_key)
                    return

                if exp_key in attempt_contexts:
                    ctx = attempt_contexts[exp_key]
                    eff_tm = ctx["eff_tm"]
                    eff_anns = ctx["eff_anns"]
                    eff_nits = ctx["eff_nits"]
                    base_rev = ctx["base_rev"]
                    state_rev = ctx["state_rev"]
                else:
                    cur_store_seq = self.get_project_revision(capture_id)
                    if getattr(studio, "_cancelled_by_user", False):
                        eff_tm = None
                        eff_anns = None
                        eff_nits = None
                    else:
                        if studio.is_disposed:
                            live_tm = getattr(studio, "_active_params_at_close", None) or studio.active_parameters
                            live_anns = (
                                getattr(studio, "_annotations_at_close", None)
                                if getattr(studio, "_annotations_at_close", None) is not None
                                else HdrCaptureDocument.serialize_annotations_snapshot(studio.document.annotations_snapshot)
                            )
                            live_nits = float(
                                getattr(studio, "_ann_white_nits_at_close", None)
                                or studio.document.annotation_reference_white_nits
                            )
                        else:
                            live_tm = studio.active_parameters
                            doc_tm = studio.document.tone_map_params
                            frozen_tm = getattr(res, "frozen_tone_map_params", None)
                            if frozen_tm is not None and live_tm == frozen_tm and doc_tm != frozen_tm:
                                live_tm = doc_tm
                            live_anns = HdrCaptureDocument.serialize_annotations_snapshot(studio.document.annotations_snapshot)
                            live_nits = float(studio.document.annotation_reference_white_nits)

                        frozen_tm_obj = getattr(res, "frozen_tone_map_params", None)
                        frozen_anns_list = getattr(res, "frozen_annotations_snapshot", None)
                        studio_unchanged_since_export = bool(
                            frozen_tm_obj is not None
                            and live_tm.to_dict() == frozen_tm_obj.to_dict()
                            and frozen_anns_list is not None
                            and live_anns == [_serialize_annotation_item(a) for a in frozen_anns_list]
                        )
                        if cur_store_seq > last_studio_store_seq[0] and (studio_unchanged_since_export or studio.is_disposed):
                            eff_tm = None
                            eff_anns = None
                            eff_nits = None
                        else:
                            eff_tm = live_tm.clamped() if hasattr(live_tm, "clamped") else live_tm
                            eff_anns = list(live_anns) if live_anns is not None else None
                            eff_nits = live_nits

                    base_rev = cur_store_seq
                    state_rev = (
                        self.allocate_revision_token()
                        if any(x is not None for x in (eff_tm, eff_anns, eff_nits))
                        else 0
                    )
                    attempt_contexts[exp_key] = {
                        "eff_tm": eff_tm,
                        "eff_anns": eff_anns,
                        "eff_nits": eff_nits,
                        "base_rev": base_rev,
                        "state_rev": state_rev,
                    }

                def _retry_export_persistence() -> bool:
                    for cand_snap in (
                        getattr(studio, "_active_export_snapshot", None),
                        getattr(studio, "_last_export_snapshot", None),
                    ):
                        if cand_snap is not None and getattr(cand_snap, "result", None) is res:
                            return bool(cand_snap.run_durable_callbacks_once())
                    try:
                        _on_studio_exported(res)
                        return True
                    except Exception:
                        return False

                try:
                    self.begin_pending_export_receipt(
                        exp_key,
                        capture_id=capture_id,
                        hdr_capture_uid=str(getattr(res, "capture_id", "") or ""),
                        workflow_origin="reopen_studio",
                        export_result=res,
                        live_tone_map_params=eff_tm,
                        live_annotations_snapshot=eff_anns,
                        live_annotation_white_nits=eff_nits,
                        base_project_revision=base_rev,
                        state_revision=state_rev,
                    )
                except Exception as journal_exc:
                    res.history_persisted = False
                    res.history_retry_pending = True
                    res.history_persistence_error = f"{type(journal_exc).__name__}: {journal_exc}"
                    with self._lock:
                        tr_rec = self._transient_unpersisted_receipts.get(exp_key)
                        if tr_rec is not None:
                            tr_rec.retry_callable = _retry_export_persistence
                    raise

                try:
                    updated_entry = self.save_hdr_project_state(
                        capture_id,
                        tone_map_params=eff_tm,
                        annotations=eff_anns,
                        annotation_white_nits=eff_nits,
                        rendered_sdr_preview=None,
                        export_result=res,
                        base_project_revision=base_rev,
                        state_revision=state_rev,
                    )
                    if updated_entry is None and capture_id not in self._deleted_capture_ids:
                        raise RuntimeError(f"save_hdr_project_state returned None for capture_id={capture_id!r}")
                except Exception as exc:
                    err_text = f"{type(exc).__name__}: {exc}"
                    try:
                        self.record_failed_export_receipt(
                            exp_key,
                            capture_id=capture_id,
                            hdr_capture_uid=str(getattr(res, "capture_id", "") or ""),
                            workflow_origin="reopen_studio",
                            export_result=res,
                            live_tone_map_params=eff_tm,
                            live_annotations_snapshot=eff_anns,
                            live_annotation_white_nits=eff_nits,
                            base_project_revision=base_rev,
                            state_revision=state_rev,
                            error_text=err_text,
                            retry_callable=_retry_export_persistence,
                        )
                    except Exception as rec_exc:
                        with self._lock:
                            tr_rec = self._transient_unpersisted_receipts.get(exp_key)
                            if tr_rec is not None:
                                tr_rec.retry_callable = _retry_export_persistence
                        raise HistoryReceiptPersistenceError(
                            f"History update failed ({err_text}) AND receipt persistence failed ({rec_exc})"
                        ) from rec_exc
                    raise

                recorded_export_keys.add(exp_key)
                attempt_contexts.pop(exp_key, None)
                self.clear_pending_export_receipt(exp_key)
                res.history_persisted = True
                res.history_retry_pending = False
                res.history_persistence_error = ""
                for cand_snap in (
                    getattr(studio, "_active_export_snapshot", None),
                    getattr(studio, "_last_export_snapshot", None),
                ):
                    if cand_snap is not None and getattr(cand_snap, "result", None) is res:
                        cand_snap.durable_callbacks_executed = True
                        cand_snap.last_durable_callback_error = None
                last_studio_store_seq[0] = self.get_project_revision(capture_id)

        def _on_studio_export_signal_fallback(res: Any) -> None:
            if res is not None and getattr(res, "history_attempts", 0) == 0:
                _on_studio_exported(res)

        studio.applied_to_capture.connect(_on_studio_applied)
        studio.register_durable_export_callback(_on_studio_exported)
        studio.export_completed.connect(_on_studio_export_signal_fallback)
        return studio

    def _ensure_startup_reconciliation_settled(self, timeout: float = 0.25) -> None:
        with self._lock:
            th = self._startup_reconcile_thread
            worker_ident = self._reconcile_worker_ident
        cur_ident = threading.get_ident()
        is_self_worker = (
            (th is not None and threading.current_thread() is th)
            or (worker_ident is not None and worker_ident == cur_ident)
        )
        if th is not None and not self._startup_reconcile_done.is_set() and not is_self_worker:
            self._startup_reconcile_done.wait(timeout=max(0.005, float(timeout)))

    def wait_for_startup_reconciliation(self, timeout: float = 2.0) -> Optional[PendingExportReconciliationReport]:
        self._ensure_startup_reconciliation_settled(timeout=timeout)
        return self.last_reconciliation_report

    def has_pending_or_disk_receipts(self) -> bool:
        with self._lock:
            if self._pending_export_receipts:
                return True
        if self.pending_exports_dir.is_dir():
            try:
                return any(self.pending_exports_dir.glob("pending_export_*.json"))
            except Exception:
                return False
        return False

    def _quarantine_invalid_receipt(
        self,
        rfile: Optional[Path],
        reason: str,
        *,
        rkey: str = "",
    ) -> Optional[Path]:
        """
        Moves an unrecoverable or malformed receipt JSON file into `self.quarantined_receipts_dir`
        so evidence is preserved on disk without leaving the bad file in the active
        `pending_exports/pending_export_*.json` queue. Never touches any referenced image files.
        """
        with self._lock:
            if rkey:
                self._pending_export_receipts.pop(rkey, None)
            if rfile is None or not rfile.exists():
                return None
            try:
                pe_dir_res = self._validate_managed_subdir(("pending_exports",), require_exists=True)
                src_res = self._resolve_and_confine_managed_path(
                    str(rfile),
                    self.pending_exports_dir,
                    label="quarantine_source_receipt",
                )
                if not src_res.is_file() or _is_symlink_or_reparse_point(src_res):
                    raise ValueError(f"Receipt quarantine source '{src_res}' is missing or a symlink/reparse point.")

                q_dir_res = self._validate_managed_subdir(("pending_exports", "quarantine"), require_exists=False)
                if not q_dir_res.exists():
                    q_dir_res.mkdir(parents=False, exist_ok=True)
                q_dir_res = self._validate_managed_subdir(("pending_exports", "quarantine"), require_exists=True)

                dest: Optional[Path] = None
                for _ in range(16):
                    cand = q_dir_res / f"{src_res.stem}_{int(time.time() * 1000)}_{secrets.token_hex(4)}{src_res.suffix}"
                    if not cand.exists() and not _is_symlink_or_reparse_point(cand):
                        dest = cand
                        break
                if dest is None:
                    raise OSError("Could not allocate a unique non-overwriting receipt quarantine filename.")

                self._validate_managed_subdir(("pending_exports",), require_exists=True)
                self._validate_managed_subdir(("pending_exports", "quarantine"), require_exists=True)
                if _is_symlink_or_reparse_point(src_res) or dest.exists() or _is_symlink_or_reparse_point(dest):
                    raise ValueError("Receipt quarantine pre-move safety check failed.")

                os.replace(str(src_res), str(dest))
                _sync_parent_directory(q_dir_res)
                _sync_parent_directory(pe_dir_res)
                if dest not in self.quarantined_receipt_paths:
                    self.quarantined_receipt_paths.append(dest)
                return dest
            except Exception as rq_exc:
                rq_warn = (
                    f"ReceiptQuarantineSafetyError({rfile.name}): Refused unsafe receipt quarantine move "
                    f"({type(rq_exc).__name__}: {rq_exc}); original receipt left in place (reason={reason})."
                )
                self.history_persistence_errors.append(rq_warn)
                return None

    def validate_receipt_output_paths(
        self,
        receipt: PendingHistoryExportReceipt,
    ) -> Tuple[bool, str, Optional[Path], Optional[Path], Optional[Path]]:
        """
        Validates that all output paths referenced by `receipt` are safe, canonical regular files
        belonging to the expected export transaction:
          - Rejects `..` path traversal, nul bytes, relative paths, device paths, symlinks escaping
            their parent directory, system directories, or paths inside `self.root_dir`.
          - Enforces format completeness (`dual_png_exr` requires both `.png` and `.exr`;
            `dual_png_jxr` requires both `.png` and `.jxr`; single formats require their target).
          - Verifies file existence, non-zero size, extension match, `shared_basename` prefix match,
            file magic header (`.png` / `.exr`), and optional recorded `file_size_map` / `file_sha256_map`.
        """
        fmt = str(receipt.export_format or "dual_png_exr").strip().lower()
        needs_sdr = fmt in ("sdr_png", "dual_png_exr", "dual_png_jxr")
        needs_exr = fmt in ("hdr_exr", "dual_png_exr")
        needs_jxr = fmt in ("hdr_jxr", "dual_png_jxr")

        if needs_sdr and not str(receipt.sdr_png_path or "").strip():
            return (False, f"Receipt '{receipt.receipt_key}' ({fmt}) is missing required sdr_png_path.", None, None, None)
        if needs_exr and not str(receipt.hdr_exr_path or "").strip():
            return (False, f"Receipt '{receipt.receipt_key}' ({fmt}) is missing required hdr_exr_path.", None, None, None)
        if needs_jxr and not str(receipt.hdr_jxr_path or "").strip():
            return (False, f"Receipt '{receipt.receipt_key}' ({fmt}) is missing required hdr_jxr_path.", None, None, None)

        store_root_resolved = self.root_dir.resolve(strict=False)
        forbidden_prefixes = ("/etc/", "/proc/", "/sys/", "/dev/", "/boot/", "c:/windows/system32", "c:/windows/syswow64")

        resolved_map: Dict[str, Optional[Path]] = {"sdr_png": None, "hdr_exr": None, "hdr_jxr": None}
        specs = (
            ("sdr_png", str(receipt.sdr_png_path or "").strip(), (".png", ".jpg", ".jpeg", ".bmp")),
            ("hdr_exr", str(receipt.hdr_exr_path or "").strip(), (".exr",)),
            ("hdr_jxr", str(receipt.hdr_jxr_path or "").strip(), (".jxr", ".wdp", ".hdp")),
        )
        for role, raw_str, allowed_exts in specs:
            if not raw_str:
                continue
            if "\x00" in raw_str or raw_str.replace("\\", "/").startswith(("//./", "//?/")):
                return (False, f"Unsafe path syntax in receipt '{receipt.receipt_key}' ({role}): {raw_str!r}", None, None, None)
            raw_p = Path(raw_str)
            if ".." in raw_p.parts or not raw_p.is_absolute():
                return (False, f"Rejected relative or traversal path in receipt '{receipt.receipt_key}' ({role}): {raw_str!r}", None, None, None)
            try:
                if raw_p.is_symlink():
                    return (False, f"Rejected symlink output path in receipt '{receipt.receipt_key}' ({role}): {raw_str!r}", None, None, None)
                cand = raw_p.resolve(strict=False)
            except Exception as exc:
                return (False, f"Failed to resolve output path in receipt '{receipt.receipt_key}' ({role}): {exc}", None, None, None)

            cand_norm = str(cand).replace("\\", "/").lower()
            if any(cand_norm.startswith(fp.replace("\\", "/")) for fp in forbidden_prefixes):
                return (False, f"Rejected system path in receipt '{receipt.receipt_key}' ({role}): '{cand}'", None, None, None)
            try:
                cand.relative_to(store_root_resolved)
                return (False, f"Rejected path pointing inside internal History store directory in receipt '{receipt.receipt_key}' ({role}): '{cand}'", None, None, None)
            except ValueError:
                pass

            if cand.suffix.lower() not in allowed_exts:
                return (False, f"Extension mismatch for {role} in receipt '{receipt.receipt_key}': '{cand.name}' not in {allowed_exts}", None, None, None)
            if not cand.exists() or not cand.is_file():
                return (False, f"Missing committed output file on disk for {role} in receipt '{receipt.receipt_key}': '{cand}'", None, None, None)
            try:
                st_size = int(cand.stat().st_size)
            except Exception as exc:
                return (False, f"Cannot stat output file '{cand}' for {role}: {exc}", None, None, None)
            if st_size <= 0:
                return (False, f"Output file for {role} is empty (0 bytes): '{cand}'", None, None, None)

            if receipt.shared_basename:
                req_stem = str(receipt.shared_basename).strip()
                if req_stem and not (cand.stem == req_stem or cand.stem.startswith(req_stem)):
                    return (
                        False,
                        f"Untrusted output filename '{cand.name}' does not match receipt shared_basename '{req_stem}'",
                        None,
                        None,
                        None,
                    )

            exp_sz = int((receipt.file_size_map or {}).get(role, 0) or 0)
            if exp_sz > 0 and st_size != exp_sz:
                return (
                    False,
                    f"Output file size mismatch for {role} ('{cand.name}'): expected {exp_sz} bytes, found {st_size} bytes",
                    None,
                    None,
                    None,
                )

            try:
                with open(cand, "rb") as fh:
                    head8 = fh.read(8)
                if cand.suffix.lower() == ".png" and head8 != b"\x89PNG\r\n\x1a\n":
                    return (False, f"Invalid PNG magic header in '{cand.name}'", None, None, None)
                if cand.suffix.lower() == ".exr" and head8[:4] != b"\x76\x2f\x31\x01":
                    return (False, f"Invalid OpenEXR magic header in '{cand.name}'", None, None, None)
            except Exception as exc:
                return (False, f"Failed reading header of '{cand.name}': {exc}", None, None, None)

            exp_sha = str((receipt.file_sha256_map or {}).get(role, "") or "").strip().lower()
            if exp_sha:
                actual_sha = hashlib.sha256(cand.read_bytes()).hexdigest().lower()
                if actual_sha != exp_sha:
                    return (
                        False,
                        f"SHA-256 digest mismatch for {role} ('{cand.name}'): expected {exp_sha[:12]}..., got {actual_sha[:12]}...",
                        None,
                        None,
                        None,
                    )
            resolved_map[role] = cand

        if resolved_map["sdr_png"] is None and resolved_map["hdr_exr"] is None and resolved_map["hdr_jxr"] is None:
            return (False, f"Receipt '{receipt.receipt_key}' has no valid committed output files.", None, None, None)
        return (True, "ok", resolved_map["sdr_png"], resolved_map["hdr_exr"], resolved_map["hdr_jxr"])

    @staticmethod
    def _is_failure_covered_by_receipt(
        disk_rec: Optional[PendingHistoryExportReceipt],
        *,
        fail_rev: int,
        fail_gen: int,
        fail_sha: str,
    ) -> bool:
        if disk_rec is None or not disk_rec.durable_on_disk:
            return False
        disk_sha = str(disk_rec.payload_sha256 or "").strip() or disk_rec.compute_payload_sha256()
        if fail_sha and disk_sha == fail_sha:
            return True
        if disk_rec.state_revision > fail_rev and disk_rec.receipt_generation >= fail_gen:
            return True
        if disk_rec.state_revision == fail_rev and disk_rec.receipt_generation > fail_gen:
            return True
        return False

    def _load_pending_receipts_from_disk(self) -> int:
        """
        Scans `self.pending_exports_dir` for persisted `pending_export_*.json` receipts
        AND checks `pending_journal_failures` in SQLite for any prior write-ahead/retry
        journal failure so unpersisted receipt errors are visibly reported across restarts.
        Never deletes a `pending_journal_failures` row merely because an older receipt with
        the same `receipt_key` exists on disk; requires `state_revision`, `failure_generation`,
        and `payload_sha256` proof that the on-disk receipt covers or supersedes the failed update.
        """
        loaded = 0
        with self._lock:
            if self.pending_exports_dir.exists() or _is_symlink_or_reparse_point(self.pending_exports_dir):
                try:
                    pe_dir_safe_load = self._validate_managed_subdir(("pending_exports",), require_exists=True)
                except Exception as pe_exc:
                    self.history_persistence_errors.append(
                        f"PendingExportsDirectoryUnsafe: Refusing to enumerate pending_exports/ ({pe_exc})."
                    )
                    pe_dir_safe_load = None
                for rfile in (sorted(pe_dir_safe_load.glob("pending_export_*.json")) if pe_dir_safe_load is not None else []):
                    try:
                        raw = rfile.read_text(encoding="utf-8")
                        data = json.loads(raw)
                        if not isinstance(data, dict):
                            raise ValueError("Pending export receipt JSON root must be an object.")
                        rkey = str(data.get("receipt_key", "")).strip()
                        if not rkey:
                            raise ValueError("Pending export receipt is missing receipt_key.")
                        rec = PendingHistoryExportReceipt.from_dict(data, receipt_file_path=rfile)
                    except Exception as exc:
                        err_msg = f"Invalid pending export receipt '{rfile.name}': {type(exc).__name__}: {exc}"
                        self.history_persistence_errors.append(err_msg)
                        self._initial_invalid_receipt_keys.append(rfile.name)
                        self._initial_errors.append(err_msg)
                        q_dest = self._quarantine_invalid_receipt(rfile, err_msg)
                        if q_dest is not None:
                            self._initial_quarantined_paths.append(str(q_dest))
                        continue

                    if (
                        (rec.capture_id and rec.capture_id in self._deleted_capture_ids)
                        or (rec.hdr_capture_uid and rec.hdr_capture_uid in self._deleted_hdr_capture_uids)
                    ):
                        self._initial_skipped_deleted_count += 1
                        try:
                            if self._on_before_tombstoned_receipt_unlink_hook is not None:
                                self._on_before_tombstoned_receipt_unlink_hook(rfile)
                            self._safe_unlink_managed_file(
                                ("pending_exports",),
                                rfile,
                                label="delete_tombstoned_receipt",
                            )
                        except Exception as tomb_exc:
                            self.history_persistence_errors.append(
                                f"TombstonedReceiptCleanupError({rfile.name}): {type(tomb_exc).__name__}: {tomb_exc}"
                            )
                        continue

                    if rec.state_revision > self._revision_seq:
                        self._revision_seq = rec.state_revision
                    if rkey not in self._pending_export_receipts:
                        self._pending_export_receipts[rkey] = rec
                        loaded += 1

            try:
                with self._connect() as conn:
                    j_rows = conn.execute(
                        "SELECT receipt_key, capture_id, hdr_capture_uid, error_text, receipt_json, "
                        "failure_generation, state_revision, payload_sha256 FROM pending_journal_failures"
                    ).fetchall()
                    for j_row in j_rows:
                        jr_key = str(j_row["receipt_key"] or "").strip()
                        if not jr_key:
                            continue
                        r_keys = j_row.keys()
                        fail_gen = int(j_row["failure_generation"] or 1) if "failure_generation" in r_keys else 1
                        fail_rev = int(j_row["state_revision"] or 0) if "state_revision" in r_keys else 0
                        fail_sha = str(j_row["payload_sha256"] or "") if "payload_sha256" in r_keys else ""
                        raw_rjson = str(j_row["receipt_json"] or "{}") if "receipt_json" in r_keys else "{}"

                        fail_rec: Optional[PendingHistoryExportReceipt] = None
                        try:
                            parsed_j = json.loads(raw_rjson)
                            if isinstance(parsed_j, dict) and parsed_j.get("receipt_key"):
                                digest = hashlib.sha1(jr_key.encode("utf-8", errors="replace")).hexdigest()[:16]
                                r_path_cand = self.pending_exports_dir / f"pending_export_{digest}.json"
                                fail_rec = PendingHistoryExportReceipt.from_dict(parsed_j, receipt_file_path=r_path_cand)
                                fail_rec.durable_on_disk = False
                                if fail_rev <= 0:
                                    fail_rev = fail_rec.state_revision
                                if fail_gen <= 1 and fail_rec.receipt_generation > 1:
                                    fail_gen = fail_rec.receipt_generation
                                if not fail_sha:
                                    fail_sha = fail_rec.payload_sha256
                        except Exception:
                            fail_rec = None

                        if fail_rev > self._revision_seq:
                            self._revision_seq = fail_rev

                        disk_rec = self._pending_export_receipts.get(jr_key)
                        if self._is_failure_covered_by_receipt(
                            disk_rec,
                            fail_rev=fail_rev,
                            fail_gen=fail_gen,
                            fail_sha=fail_sha,
                        ):
                            conn.execute(
                                "DELETE FROM pending_journal_failures WHERE receipt_key = ? AND state_revision <= ? AND failure_generation <= ?",
                                (jr_key, disk_rec.state_revision, disk_rec.receipt_generation),
                            )
                            self.unresolved_journal_failures.pop(jr_key, None)
                            self._transient_unpersisted_receipts.pop(jr_key, None)
                            continue

                        jr_err = str(j_row["error_text"] or f"Unpersisted receipt journal failure for '{jr_key}'")
                        self.unresolved_journal_failures[jr_key] = jr_err
                        if fail_rec is not None:
                            fail_rec.last_error = jr_err
                            self._transient_unpersisted_receipts[jr_key] = fail_rec
                        if jr_err not in self.history_persistence_errors:
                            self.history_persistence_errors.append(jr_err)
                        if jr_err not in self._initial_errors:
                            self._initial_errors.append(jr_err)
                    conn.commit()
            except Exception:
                pass

            self.startup_discovered_receipts = list(self._pending_export_receipts.values())
        return loaded

    def schedule_startup_reconciliation(self, *, async_mode: bool = True) -> Optional[threading.Thread]:
        """
        Schedules a bounded, non-blocking background pass to reconcile any pending export
        receipts discovered on disk after database initialization.
        Worker registration and start occur atomically inside `self._lock`.
        """
        def _worker() -> None:
            with self._lock:
                self._reconcile_worker_ident = threading.get_ident()
            try:
                if not self._shutdown_event.is_set():
                    self.reconcile_pending_exports_detailed(_from_auto_lifecycle=True)
            except Exception as exc:
                with self._lock:
                    self.history_persistence_errors.append(f"{type(exc).__name__}: {exc}")
            finally:
                with self._lock:
                    if self._reconcile_worker_ident == threading.get_ident():
                        self._reconcile_worker_ident = None
                self._startup_reconcile_done.set()

        with self._lock:
            if self._shutdown_event.is_set():
                return None
            self._load_pending_receipts_from_disk()
            if (
                not self._pending_export_receipts
                and not self._initial_invalid_receipt_keys
                and self._initial_skipped_deleted_count == 0
            ):
                return None
            if self._startup_reconcile_thread is not None and self._startup_reconcile_thread.is_alive():
                return self._startup_reconcile_thread
            self._startup_reconcile_done.clear()
            if not async_mode:
                pass
            else:
                th = threading.Thread(
                    target=_worker,
                    name="PrismwakeHistoryStartupReconcile",
                    daemon=True,
                )
                self._startup_reconcile_thread = th
                th.start()
                return th

        _worker()
        return None

    @property
    def pending_export_receipts(self) -> List[PendingHistoryExportReceipt]:
        self._ensure_startup_reconciliation_settled()
        with self._lock:
            return [
                r for r in self._pending_export_receipts.values()
                if r.status != "completed" and (r.attempts >= 1 or r.status == "retry_pending")
            ]

    @staticmethod
    def _extract_export_integrity_maps(export_result: Optional[Any]) -> Tuple[Dict[str, str], Dict[str, int]]:
        sha_map: Dict[str, str] = {}
        sz_map: Dict[str, int] = {}
        if export_result is None:
            return sha_map, sz_map
        for v in getattr(export_result, "variants", ()) or ():
            v_role = str(getattr(v, "variant_role", "") or "")
            v_sha = str(getattr(v, "sha256_hex", "") or "").strip()
            v_sz = int(getattr(v, "file_size_bytes", 0) or 0)
            if v_role in ("sdr_png", "hdr_exr", "hdr_jxr"):
                if v_sha:
                    sha_map[v_role] = v_sha
                if v_sz > 0:
                    sz_map[v_role] = v_sz
        return sha_map, sz_map

    def begin_pending_export_receipt(
        self,
        receipt_key: str,
        *,
        capture_id: str = "",
        hdr_capture_uid: str = "",
        workflow_origin: str = "reopen_studio",
        export_result: Optional[Any] = None,
        live_tone_map_params: Optional[Any] = None,
        live_annotations_snapshot: Optional[Sequence[Any]] = None,
        live_annotation_white_nits: Optional[float] = None,
        base_project_revision: int = 0,
        state_revision: int = 0,
        capture_mode: str = "region",
    ) -> Optional[PendingHistoryExportReceipt]:
        """
        Write-ahead receipt journal: atomically persists a `PendingHistoryExportReceipt`
        with `status='pending_history'` and `attempts=0` BEFORE entering the SQLite/manifest
        History transaction so that a hard crash between file commit and History commit
        always leaves a complete, recoverable receipt on disk.
        """
        if (
            (capture_id and capture_id in self._deleted_capture_ids)
            or (hdr_capture_uid and hdr_capture_uid in self._deleted_hdr_capture_uids)
        ):
            return None
        with self._lock:
            existing = self._pending_export_receipts.get(receipt_key)
            if (
                existing is not None
                and existing.attempts >= 1
                and existing.durable_on_disk
                and existing.receipt_file_path is not None
                and existing.receipt_file_path.is_file()
                and existing.receipt_file_path.stat().st_size > 0
            ):
                return existing
        return self.record_failed_export_receipt(
            receipt_key,
            capture_id=capture_id,
            hdr_capture_uid=hdr_capture_uid,
            workflow_origin=workflow_origin,
            export_result=export_result,
            live_tone_map_params=live_tone_map_params,
            live_annotations_snapshot=live_annotations_snapshot,
            live_annotation_white_nits=live_annotation_white_nits,
            base_project_revision=base_project_revision,
            state_revision=state_revision,
            capture_mode=capture_mode,
            error_text="",
            retry_callable=None,
            _is_write_ahead_precommit=True,
        )

    def _persist_and_verify_receipt_on_disk(
        self,
        receipt: PendingHistoryExportReceipt,
        receipt_path: Path,
        payload_json: str,
    ) -> None:
        self._confine_managed_target_for_io("receipt", receipt_path, op_label="write_pending_receipt")
        _atomic_write_text(payload_json, receipt_path, sync_parent=True)
        if not receipt_path.is_file() or receipt_path.stat().st_size <= 0:
            raise HistoryReceiptPersistenceError(
                f"Receipt file '{receipt_path}' does not exist or is empty after atomic write."
            )
        readback_raw = receipt_path.read_text(encoding="utf-8")
        readback_dict = json.loads(readback_raw)
        verified = PendingHistoryExportReceipt.from_dict(readback_dict, receipt_file_path=receipt_path)
        if (
            verified.receipt_key != receipt.receipt_key
            or verified.capture_id != receipt.capture_id
            or verified.hdr_capture_uid != receipt.hdr_capture_uid
            or verified.state_revision != receipt.state_revision
            or verified.export_format != receipt.export_format
        ):
            raise HistoryReceiptPersistenceError(
                f"Readback verification mismatch for receipt '{receipt.receipt_key}' in '{receipt_path}'."
            )

    def record_failed_export_receipt(
        self,
        receipt_key: str,
        *,
        capture_id: str = "",
        hdr_capture_uid: str = "",
        workflow_origin: str = "reopen_studio",
        export_result: Optional[Any] = None,
        live_tone_map_params: Optional[Any] = None,
        live_annotations_snapshot: Optional[Sequence[Any]] = None,
        live_annotation_white_nits: Optional[float] = None,
        base_project_revision: int = 0,
        state_revision: int = 0,
        capture_mode: str = "region",
        error_text: str = "",
        retry_callable: Optional[Callable[[], bool]] = None,
        _is_write_ahead_precommit: bool = False,
    ) -> PendingHistoryExportReceipt:
        """
        Durably persists a retryable export receipt on disk (`pending_exports/`) and in memory
        only after temp write, flush, `os.fsync`, atomic `os.replace`, parent-directory sync,
        and readback verification succeed. Raises `HistoryReceiptPersistenceError` if disk
        persistence fails so callers never treat an unpersisted receipt as durable.
        """
        frozen_tm_dict: Dict[str, Any] = {}
        frozen_anns_list: List[Dict[str, Any]] = []
        frozen_nits: float = 203.0
        if export_result is not None:
            raw_ftm = getattr(export_result, "frozen_tone_map_params", None)
            if hasattr(raw_ftm, "to_dict"):
                frozen_tm_dict = raw_ftm.to_dict()
            elif isinstance(raw_ftm, dict):
                frozen_tm_dict = dict(raw_ftm)
            raw_fanns = getattr(export_result, "frozen_annotations_snapshot", None)
            if raw_fanns is not None:
                frozen_anns_list = [_serialize_annotation_item(a) for a in raw_fanns]
            frozen_nits = float(getattr(export_result, "frozen_annotation_white_nits", 203.0) or 203.0)

        live_tm_dict: Optional[Dict[str, Any]] = None
        if hasattr(live_tone_map_params, "to_dict"):
            live_tm_dict = live_tone_map_params.to_dict()
        elif isinstance(live_tone_map_params, dict):
            live_tm_dict = dict(live_tone_map_params)

        live_anns_list: Optional[List[Dict[str, Any]]] = (
            [_serialize_annotation_item(a) for a in live_annotations_snapshot]
            if live_annotations_snapshot is not None
            else None
        )

        digest = hashlib.sha1(receipt_key.encode("utf-8", errors="replace")).hexdigest()[:16]
        receipt_path = self.pending_exports_dir / f"pending_export_{digest}.json"
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        sha_map, sz_map = self._extract_export_integrity_maps(export_result)
        with self._lock:
            if error_text:
                self.history_persistence_errors.append(str(error_text))
            prev_disk = self._pending_export_receipts.get(receipt_key)
            prev_trans = self._transient_unpersisted_receipts.get(receipt_key)
            prev = prev_trans if (prev_trans is not None and (prev_disk is None or prev_trans.receipt_generation >= prev_disk.receipt_generation)) else prev_disk
            max_prev_gen = max(
                int(prev_disk.receipt_generation or 0) if prev_disk is not None else 0,
                int(prev_trans.receipt_generation or 0) if prev_trans is not None else 0,
            )
            eff_generation = max_prev_gen + 1

            if _is_write_ahead_precommit:
                attempts = 0
                eff_status = "pending_history"
            else:
                attempts = (prev.attempts + 1) if (prev is not None and prev.attempts >= 1) else 1
                eff_status = "retry_pending"
            eff_base_rev = int(base_project_revision) if int(base_project_revision or 0) > 0 else (
                prev.base_project_revision if prev is not None else (self.get_project_revision(capture_id) if capture_id else 0)
            )
            eff_state_rev = int(state_revision) if int(state_revision or 0) > 0 else (
                prev.state_revision if (prev is not None and prev.state_revision > 0) else self.allocate_revision_token()
            )
            crop_meta_dict: Dict[str, Any] = {}
            if prev is not None and prev.crop_metadata:
                crop_meta_dict = dict(prev.crop_metadata)
            elif capture_id:
                man_c = self.load_hdr_project_manifest(capture_id)
                if man_c is not None and man_c.crop_metadata:
                    crop_meta_dict = dict(man_c.crop_metadata)

            receipt = PendingHistoryExportReceipt(
                receipt_key=receipt_key,
                schema_version=PENDING_EXPORT_RECEIPT_SCHEMA_VERSION,
                capture_id=str(capture_id or ""),
                hdr_capture_uid=str(hdr_capture_uid or ""),
                workflow_origin=str(workflow_origin or "reopen_studio"),
                export_format=str(getattr(export_result, "export_format", "dual_png_exr") if export_result is not None else (prev.export_format if prev is not None else "dual_png_exr")),
                shared_basename=str(getattr(export_result, "shared_basename", "") if export_result is not None else (prev.shared_basename if prev is not None else "")),
                sdr_png_path=str(getattr(export_result, "sdr_png_path", "") or "") if export_result is not None else (prev.sdr_png_path if prev is not None else ""),
                hdr_exr_path=str(getattr(export_result, "hdr_exr_path", "") or "") if export_result is not None else (prev.hdr_exr_path if prev is not None else ""),
                hdr_jxr_path=str(getattr(export_result, "hdr_jxr_path", "") or "") if export_result is not None else (prev.hdr_jxr_path if prev is not None else ""),
                frozen_tone_map_params=frozen_tm_dict or (dict(prev.frozen_tone_map_params) if prev is not None else {}),
                frozen_annotations_snapshot=frozen_anns_list or (list(prev.frozen_annotations_snapshot) if prev is not None else []),
                frozen_annotation_white_nits=frozen_nits,
                live_tone_map_params=live_tm_dict,
                live_annotations_snapshot=live_anns_list,
                live_annotation_white_nits=float(live_annotation_white_nits) if live_annotation_white_nits is not None else None,
                base_project_revision=eff_base_rev,
                state_revision=eff_state_rev,
                capture_mode=str(capture_mode or "region"),
                crop_metadata=crop_meta_dict,
                last_error=str(error_text or ""),
                attempts=attempts,
                status=eff_status,
                receipt_generation=eff_generation,
                file_sha256_map=sha_map or (dict(prev.file_sha256_map) if prev is not None else {}),
                file_size_map=sz_map or (dict(prev.file_size_map) if prev is not None else {}),
                created_at=prev.created_at if (prev is not None and prev.created_at) else now_iso,
                receipt_file_path=receipt_path,
                durable_on_disk=False,
                retry_callable=retry_callable if retry_callable is not None else (prev.retry_callable if prev is not None else None),
            )
            receipt.payload_sha256 = receipt.compute_payload_sha256()
            payload_json = json.dumps(receipt.to_dict(), indent=2, sort_keys=True)

        had_prior_durable = bool(prev_disk is not None and prev_disk.durable_on_disk and receipt_path.is_file())
        prior_text: Optional[str] = None
        prior_sha: Optional[str] = None
        if had_prior_durable:
            try:
                prior_text = receipt_path.read_text(encoding="utf-8")
                prior_sha = hashlib.sha256(prior_text.encode("utf-8")).hexdigest()
            except Exception:
                prior_text = None
                prior_sha = None

        try:
            self._persist_and_verify_receipt_on_disk(receipt, receipt_path, payload_json)
        except Exception as exc:
            j_err = f"HistoryReceiptPersistenceError({receipt_key}): {type(exc).__name__}: {exc}"
            with self._lock:
                if had_prior_durable and prior_text is not None and prev_disk is not None:
                    # Atomically restore prior durable receipt via sibling temp + fsync + replace + verification
                    try:
                        cur_ok = (
                            receipt_path.is_file()
                            and hashlib.sha256(receipt_path.read_text(encoding="utf-8").encode("utf-8")).hexdigest() == prior_sha
                        )
                    except Exception:
                        cur_ok = False
                    if not cur_ok:
                        try:
                            self._safe_write_managed_text("receipt", prior_text, receipt_path)
                            rb_loaded = PendingHistoryExportReceipt.from_dict(
                                json.loads(receipt_path.read_text(encoding="utf-8")),
                                receipt_file_path=receipt_path,
                            )
                            if rb_loaded.receipt_key == receipt_key:
                                prev_disk.durable_on_disk = True
                                self._pending_export_receipts[receipt_key] = prev_disk
                        except Exception as rb_rec_exc:
                            self.history_persistence_errors.append(
                                f"ReceiptRollbackRestoreError({receipt_key}): {type(rb_rec_exc).__name__}: {rb_rec_exc}"
                            )
                else:
                    try:
                        self._safe_unlink_managed_file("receipt", receipt_path, label="receipt_first_abort_cleanup")
                    except Exception as rb_un_exc:
                        self.history_persistence_errors.append(
                            f"ReceiptAbortCleanupError({receipt_key}): {type(rb_un_exc).__name__}: {rb_un_exc}"
                        )
                    self._pending_export_receipts.pop(receipt_key, None)

                receipt.durable_on_disk = False
                receipt.last_error = j_err
                self._transient_unpersisted_receipts[receipt_key] = receipt
                self.unresolved_journal_failures[receipt_key] = j_err
                self.history_persistence_errors.append(j_err)
                try:
                    with self._connect() as conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO pending_journal_failures (
                                receipt_key, capture_id, hdr_capture_uid, error_text, receipt_json,
                                created_at, failure_generation, state_revision, payload_sha256
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                receipt_key,
                                receipt.capture_id,
                                receipt.hdr_capture_uid,
                                j_err,
                                payload_json,
                                now_iso,
                                int(receipt.receipt_generation),
                                int(receipt.state_revision),
                                str(receipt.payload_sha256),
                            ),
                        )
                        conn.commit()
                except Exception as db_j_exc:
                    compound_j = f"{j_err} [SQLite failure journal also failed: {type(db_j_exc).__name__}: {db_j_exc}]"
                    self.unresolved_journal_failures[receipt_key] = compound_j
                    self.history_persistence_errors.append(compound_j)
                    raise HistoryReceiptPersistenceError(compound_j) from exc
            if isinstance(exc, HistoryReceiptPersistenceError):
                raise
            raise HistoryReceiptPersistenceError(j_err) from exc

        with self._lock:
            receipt.durable_on_disk = True
            self._pending_export_receipts[receipt_key] = receipt
            tr_prev = self._transient_unpersisted_receipts.get(receipt_key)
            if tr_prev is None or (
                receipt.state_revision >= tr_prev.state_revision
                and receipt.receipt_generation >= tr_prev.receipt_generation
            ):
                self._transient_unpersisted_receipts.pop(receipt_key, None)
                self.unresolved_journal_failures.pop(receipt_key, None)
            while len(self._pending_export_receipts) > 128:
                self._pending_export_receipts.popitem(last=False)
            try:
                with self._connect() as conn:
                    conn.execute(
                        "DELETE FROM pending_journal_failures WHERE receipt_key = ? AND state_revision <= ? AND failure_generation <= ?",
                        (receipt_key, int(receipt.state_revision), int(receipt.receipt_generation)),
                    )
                    conn.commit()
            except Exception:
                pass
        return receipt

    def retry_unpersisted_journal_failures(self) -> int:
        """
        Attempts to durably persist any in-memory/SQLite `pending_journal_failures` (`_transient_unpersisted_receipts`)
        onto disk (`pending_exports/`) and clears each failure row ONLY after disk persistence and
        readback verification succeed.
        """
        persisted_count = 0
        with self._lock:
            candidates = list(self._transient_unpersisted_receipts.items())
        for rkey, tr_rec in candidates:
            digest = hashlib.sha1(rkey.encode("utf-8", errors="replace")).hexdigest()[:16]
            rpath = tr_rec.receipt_file_path or (self.pending_exports_dir / f"pending_export_{digest}.json")
            tr_rec.receipt_file_path = rpath
            tr_rec.payload_sha256 = tr_rec.compute_payload_sha256()
            p_json = json.dumps(tr_rec.to_dict(), indent=2, sort_keys=True)
            try:
                self._persist_and_verify_receipt_on_disk(tr_rec, rpath, p_json)
            except Exception:
                continue
            with self._lock:
                tr_rec.durable_on_disk = True
                self._pending_export_receipts[rkey] = tr_rec
                self._transient_unpersisted_receipts.pop(rkey, None)
                self.unresolved_journal_failures.pop(rkey, None)
                try:
                    with self._connect() as conn:
                        conn.execute(
                            "DELETE FROM pending_journal_failures WHERE receipt_key = ? AND state_revision <= ? AND failure_generation <= ?",
                            (rkey, int(tr_rec.state_revision), int(tr_rec.receipt_generation)),
                        )
                        conn.commit()
                except Exception:
                    pass
                persisted_count += 1
        return persisted_count

    def clear_pending_export_receipt(
        self,
        receipt_key: str,
        *,
        expected_generation: Optional[int] = None,
        expected_state_revision: Optional[int] = None,
    ) -> bool:
        """
        Generation-aware, lock-serialized receipt clear:
          - Refuses to clear a newer generation/state_revision than the caller's expected generation.
          - Performs confined disk unlink FIRST while holding `self._lock`.
          - If disk unlink fails, retains recoverable failure state (`unresolved_journal_failures` /
            `pending_cleanup_failures`) instead of silently dropping state.
          - Returns True if cleared cleanly (or already absent), False if skipped due to newer
            generation or failed disk cleanup.
        """
        with self._lock:
            cur_rec = self._pending_export_receipts.get(receipt_key)
            if cur_rec is not None:
                if expected_generation is not None and cur_rec.receipt_generation > int(expected_generation):
                    return False
                if expected_state_revision is not None and cur_rec.state_revision > int(expected_state_revision):
                    return False

            digest = hashlib.sha1(receipt_key.encode("utf-8", errors="replace")).hexdigest()[:16]
            target_p = (
                cur_rec.receipt_file_path
                if (cur_rec is not None and cur_rec.receipt_file_path is not None)
                else (self.pending_exports_dir / f"pending_export_{digest}.json")
            )

            # Check on-disk receipt generation before unlinking when expected_generation is given
            if (expected_generation is not None or expected_state_revision is not None) and target_p.is_file() and not _is_symlink_or_reparse_point(target_p):
                try:
                    d_on_disk = json.loads(target_p.read_text(encoding="utf-8"))
                    if isinstance(d_on_disk, dict):
                        disk_gen = int(d_on_disk.get("receipt_generation", 0) or 0)
                        disk_rev = int(d_on_disk.get("state_revision", 0) or 0)
                        if expected_generation is not None and disk_gen > int(expected_generation):
                            return False
                        if expected_state_revision is not None and disk_rev > int(expected_state_revision):
                            return False
                except Exception:
                    pass

            if target_p.exists() or _is_symlink_or_reparse_point(target_p):
                try:
                    self._safe_unlink_managed_file(("pending_exports",), target_p, label="clear_pending_receipt")
                except Exception as cl_exc:
                    err_cl = f"ReceiptCleanupPending({receipt_key}): {type(cl_exc).__name__}: {cl_exc}"
                    self.pending_cleanup_failures[f"receipt:{receipt_key}"] = err_cl
                    self.unresolved_journal_failures[receipt_key] = err_cl
                    self.history_persistence_errors.append(err_cl)
                    return False

            self._pending_export_receipts.pop(receipt_key, None)
            self._transient_unpersisted_receipts.pop(receipt_key, None)
            self.unresolved_journal_failures.pop(receipt_key, None)
            self.pending_cleanup_failures.pop(f"receipt:{receipt_key}", None)
            try:
                with self._connect() as conn:
                    if expected_generation is not None:
                        conn.execute(
                            "DELETE FROM pending_journal_failures WHERE receipt_key = ? AND failure_generation <= ?",
                            (receipt_key, int(expected_generation)),
                        )
                    else:
                        conn.execute("DELETE FROM pending_journal_failures WHERE receipt_key = ?", (receipt_key,))
                    conn.commit()
            except Exception as db_cl_exc:
                err_db = f"ReceiptDbCleanupError({receipt_key}): {type(db_cl_exc).__name__}: {db_cl_exc}"
                self.history_persistence_errors.append(err_db)
                return False
            return True

    MAX_AUTO_RECEIPT_ATTEMPTS: int = 8

    def reconcile_pending_exports_detailed(
        self,
        *,
        _from_auto_lifecycle: bool = False,
        force_retry: bool = False,
    ) -> PendingExportReconciliationReport:
        """
        Reconciles pending committed exports whose initial History SQLite/manifest update failed:
          - Validates JSON receipts and committed PNG/EXR/JXR files on disk.
          - Enforces monotonic `project_revision` checks (`current_rev >= receipt.state_revision`)
            so an older receipt NEVER overwrites a newer editable project state.
          - Returns a structured `PendingExportReconciliationReport` and updates
            `self.last_reconciliation_report`.
        """
        from hdrstudio.document import ToneMapParameters
        from hdrstudio.export_pipeline import DualExportResult

        t0 = time.perf_counter()
        if not _from_auto_lifecycle:
            self._ensure_startup_reconciliation_settled()

        report = PendingExportReconciliationReport()
        with self._lock:
            if self._shutdown_event.is_set():
                return PendingExportReconciliationReport()
            was_in_reconcile = self._in_reconcile
            self._in_reconcile = True
            try:
                if self._initial_invalid_receipt_keys:
                    report.invalid_or_orphaned_count += len(self._initial_invalid_receipt_keys)
                    report.invalid_keys.extend(self._initial_invalid_receipt_keys)
                    self._initial_invalid_receipt_keys.clear()
                if self._initial_quarantined_paths:
                    report.quarantined_paths.extend(self._initial_quarantined_paths)
                    self._initial_quarantined_paths.clear()
                if self._initial_errors:
                    report.errors.extend(self._initial_errors)
                    self._initial_errors.clear()
                if self._initial_skipped_deleted_count > 0:
                    report.skipped_deleted_count += self._initial_skipped_deleted_count
                    self._initial_skipped_deleted_count = 0

                if self.pending_exports_dir.exists() or _is_symlink_or_reparse_point(self.pending_exports_dir):
                    try:
                        pe_dir_safe_rec = self._validate_managed_subdir(("pending_exports",), require_exists=True)
                    except Exception as pe_exc:
                        self.history_persistence_errors.append(
                            f"PendingExportsDirectoryUnsafe: Refusing to enumerate pending_exports/ ({pe_exc})."
                        )
                        pe_dir_safe_rec = None
                    for rfile in (sorted(pe_dir_safe_rec.glob("pending_export_*.json")) if pe_dir_safe_rec is not None else []):
                        try:
                            data = json.loads(rfile.read_text(encoding="utf-8"))
                            if not isinstance(data, dict) or not str(data.get("receipt_key", "")).strip():
                                raise ValueError("Missing receipt_key in pending export JSON")
                            rkey = str(data["receipt_key"]).strip()
                            if rkey not in self._pending_export_receipts:
                                rec_loaded = PendingHistoryExportReceipt.from_dict(
                                    data, receipt_file_path=rfile
                                )
                                if rec_loaded.state_revision > self._revision_seq:
                                    self._revision_seq = rec_loaded.state_revision
                                self._pending_export_receipts[rkey] = rec_loaded
                        except Exception as exc:
                            err_s = f"Corrupt receipt '{rfile.name}': {type(exc).__name__}: {exc}"
                            self.history_persistence_errors.append(err_s)
                            report.invalid_or_orphaned_count += 1
                            report.invalid_keys.append(rfile.name)
                            report.errors.append(err_s)
                            q_dest = self._quarantine_invalid_receipt(rfile, err_s)
                            if q_dest is not None:
                                report.quarantined_paths.append(str(q_dest))

                for jr_key, jr_err in list(self.unresolved_journal_failures.items()):
                    report.unresolved_count += 1
                    if jr_key not in report.unresolved_keys:
                        report.unresolved_keys.append(jr_key)
                    if jr_err not in report.errors:
                        report.errors.append(jr_err)

                pending_items = sorted(
                    list(self._pending_export_receipts.items()),
                    key=lambda kv: (
                        kv[1].state_revision if kv[1].state_revision > 0 else 10**9,
                        kv[1].created_at,
                        kv[0],
                    ),
                )
                report.discovered_count = (
                    len(pending_items)
                    + report.unresolved_count
                    + report.invalid_or_orphaned_count
                    + report.skipped_deleted_count
                )

                for rkey, receipt in pending_items:
                    if rkey in self.unresolved_journal_failures:
                        # A newer update for this receipt_key failed to persist to disk; do not let the older on-disk
                        # receipt silently clear or mask the newer unresolved failure.
                        continue
                    if (
                        (receipt.capture_id and receipt.capture_id in self._deleted_capture_ids)
                        or (receipt.hdr_capture_uid and receipt.hdr_capture_uid in self._deleted_hdr_capture_uids)
                    ):
                        self.clear_pending_export_receipt(rkey)
                        report.skipped_deleted_count += 1
                        continue

                    if (
                        _from_auto_lifecycle
                        and not force_retry
                        and receipt.attempts > self.MAX_AUTO_RECEIPT_ATTEMPTS
                    ):
                        report.unresolved_count += 1
                        report.unresolved_keys.append(rkey)
                        continue

                    if receipt.retry_callable is not None:
                        try:
                            if receipt.retry_callable():
                                self.clear_pending_export_receipt(rkey)
                                report.reconciled_count += 1
                                report.reconciled_keys.append(rkey)
                                continue
                            else:
                                # retry_callable caught the error internally; record unresolved for this pass
                                receipt.attempts += 1
                                report.unresolved_count += 1
                                report.unresolved_keys.append(rkey)
                                if receipt.last_error:
                                    report.errors.append(receipt.last_error)
                                continue
                        except Exception as exc:
                            err_s = f"{type(exc).__name__}: {exc}"
                            receipt.attempts += 1
                            receipt.last_error = err_s
                            report.unresolved_count += 1
                            report.unresolved_keys.append(rkey)
                            report.errors.append(err_s)
                            continue

                    # Fallback reconstruction from receipt fields (e.g. after Studio disposal or restart)
                    try:
                        ok_paths, path_reason, sdr_p, exr_p, jxr_p = self.validate_receipt_output_paths(receipt)
                        if not ok_paths:
                            self.history_persistence_errors.append(path_reason)
                            report.invalid_or_orphaned_count += 1
                            report.invalid_keys.append(rkey)
                            report.errors.append(path_reason)
                            q_dest = self._quarantine_invalid_receipt(receipt.receipt_file_path, path_reason, rkey=rkey)
                            if q_dest is not None:
                                report.quarantined_paths.append(str(q_dest))
                            continue

                        # Crash-window idempotency check: if History transaction ALREADY committed
                        # all expected variant files and project_revision >= state_revision before a crash
                        # in receipt cleanup, complete receipt cleanup without re-writing SQLite!
                        cand_cid = (
                            receipt.capture_id
                            if receipt.workflow_origin == "reopen_studio"
                            else (receipt.capture_id or self.find_capture_id_by_hdr_uid(receipt.hdr_capture_uid))
                        )
                        if cand_cid and self.get_entry(cand_cid) is not None:
                            existing_vars = {os.path.normcase(str(Path(v.file_path).resolve(strict=False))) for v in self.get_capture_variants(cand_cid)}
                            expected_files = [
                                os.path.normcase(str(p.resolve(strict=False)))
                                for p in (sdr_p, exr_p, jxr_p)
                                if p is not None
                            ]
                            cur_rev_chk = self.get_project_revision(cand_cid)
                            if (
                                expected_files
                                and all(ef in existing_vars for ef in expected_files)
                                and (receipt.state_revision <= 0 or cur_rev_chk >= receipt.state_revision)
                            ):
                                self.clear_pending_export_receipt(rkey)
                                report.reconciled_count += 1
                                report.already_committed_count += 1
                                report.reconciled_keys.append(rkey)
                                continue

                        frozen_tm = (
                            ToneMapParameters.from_dict(receipt.frozen_tone_map_params)
                            if receipt.frozen_tone_map_params
                            else ToneMapParameters()
                        )
                        reconstructed_res = DualExportResult(
                            ok=True,
                            export_format=receipt.export_format,
                            capture_id=receipt.hdr_capture_uid or receipt.capture_id,
                            shared_basename=receipt.shared_basename,
                            sdr_png_path=sdr_p,
                            hdr_exr_path=exr_p,
                            hdr_jxr_path=jxr_p,
                            frozen_annotations_snapshot=list(receipt.frozen_annotations_snapshot or []),
                            frozen_tone_map_params=frozen_tm,
                            frozen_annotation_white_nits=float(receipt.frozen_annotation_white_nits),
                            files_committed=True,
                        )
                        live_tm = (
                            ToneMapParameters.from_dict(receipt.live_tone_map_params)
                            if isinstance(receipt.live_tone_map_params, dict) and receipt.live_tone_map_params
                            else None
                        )
                        if receipt.workflow_origin == "reopen_studio" and receipt.capture_id:
                            if self.get_entry(receipt.capture_id) is None:
                                orphan_msg = f"Receipt '{rkey}' references non-existent capture_id '{receipt.capture_id}'"
                                self.history_persistence_errors.append(orphan_msg)
                                report.invalid_or_orphaned_count += 1
                                report.invalid_keys.append(rkey)
                                report.errors.append(orphan_msg)
                                q_dest = self._quarantine_invalid_receipt(receipt.receipt_file_path, orphan_msg, rkey=rkey)
                                if q_dest is not None:
                                    report.quarantined_paths.append(str(q_dest))
                                continue
                            ent = self.save_hdr_project_state(
                                receipt.capture_id,
                                tone_map_params=live_tm,
                                annotations=receipt.live_annotations_snapshot,
                                annotation_white_nits=receipt.live_annotation_white_nits,
                                rendered_sdr_preview=None,
                                export_result=reconstructed_res,
                                base_project_revision=receipt.base_project_revision,
                                state_revision=receipt.state_revision,
                            )
                            if ent is not None:
                                self.clear_pending_export_receipt(rkey)
                                report.reconciled_count += 1
                                report.reconciled_keys.append(rkey)
                            else:
                                report.unresolved_count += 1
                                report.unresolved_keys.append(rkey)
                        else:
                            existing_cid = (
                                receipt.capture_id
                                or self.find_capture_id_by_hdr_uid(receipt.hdr_capture_uid)
                            )
                            if existing_cid and self.get_entry(existing_cid) is not None:
                                ent = self.save_hdr_project_state(
                                    existing_cid,
                                    tone_map_params=live_tm,
                                    annotations=receipt.live_annotations_snapshot,
                                    annotation_white_nits=receipt.live_annotation_white_nits,
                                    rendered_sdr_preview=None,
                                    export_result=reconstructed_res,
                                    base_project_revision=receipt.base_project_revision,
                                    state_revision=receipt.state_revision,
                                    use_overlay_export_roles=True,
                                )
                            else:
                                ent = self.record_capture(
                                    image_source=None,
                                    capture_mode=receipt.capture_mode or "region",
                                    external_save_path=reconstructed_res.primary_path,
                                    was_saved_or_copied=True,
                                    export_result=reconstructed_res,
                                    tone_map_params=live_tm or frozen_tm,
                                    annotations=receipt.live_annotations_snapshot if receipt.live_annotations_snapshot is not None else receipt.frozen_annotations_snapshot,
                                    annotation_white_nits=float(receipt.live_annotation_white_nits or receipt.frozen_annotation_white_nits or 203.0),
                                    crop_metadata=receipt.crop_metadata or None,
                                    hdr_capture_uid=receipt.hdr_capture_uid,
                                    existing_capture_id=receipt.capture_id or None,
                                    base_project_revision=receipt.base_project_revision,
                                    state_revision=receipt.state_revision,
                                )
                            if ent is not None:
                                self.clear_pending_export_receipt(rkey)
                                report.reconciled_count += 1
                                report.reconciled_keys.append(rkey)
                            else:
                                report.unresolved_count += 1
                                report.unresolved_keys.append(rkey)
                    except Exception as exc:
                        err_s = f"{type(exc).__name__}: {exc}"
                        receipt.attempts += 1
                        receipt.last_error = err_s
                        self.history_persistence_errors.append(err_s)
                        report.unresolved_count += 1
                        report.unresolved_keys.append(rkey)
                        report.errors.append(err_s)
                        if receipt.receipt_file_path is not None:
                            try:
                                _atomic_write_text(
                                    json.dumps(receipt.to_dict(), indent=2, sort_keys=True),
                                    receipt.receipt_file_path,
                                )
                            except Exception:
                                pass

                if _from_auto_lifecycle:
                    if report.reconciled_count > 0:
                        self._unacknowledged_auto_reconciled_count += report.reconciled_count
                    if report.discovered_count > 0:
                        if self._unacknowledged_auto_report is None:
                            self._unacknowledged_auto_report = PendingExportReconciliationReport(
                                discovered_count=report.discovered_count,
                                reconciled_count=report.reconciled_count,
                                already_committed_count=report.already_committed_count,
                                unresolved_count=report.unresolved_count,
                                invalid_or_orphaned_count=report.invalid_or_orphaned_count,
                                skipped_deleted_count=report.skipped_deleted_count,
                                reconciled_keys=list(report.reconciled_keys),
                                unresolved_keys=list(report.unresolved_keys),
                                invalid_keys=list(report.invalid_keys),
                                quarantined_paths=list(report.quarantined_paths),
                                errors=list(report.errors),
                            )
                        else:
                            ua = self._unacknowledged_auto_report
                            ua.discovered_count += report.discovered_count
                            ua.reconciled_count += report.reconciled_count
                            ua.already_committed_count += report.already_committed_count
                            ua.unresolved_count = report.unresolved_count
                            ua.invalid_or_orphaned_count += report.invalid_or_orphaned_count
                            ua.skipped_deleted_count += report.skipped_deleted_count
                            ua.reconciled_keys.extend(report.reconciled_keys)
                            ua.invalid_keys.extend(report.invalid_keys)
                            ua.quarantined_paths.extend(report.quarantined_paths)
                            ua.errors.extend(report.errors)
                elif self._unacknowledged_auto_report is not None:
                    ua = self._unacknowledged_auto_report
                    self._unacknowledged_auto_report = None
                    report.discovered_count += ua.discovered_count
                    report.reconciled_count += ua.reconciled_count
                    report.already_committed_count += ua.already_committed_count
                    report.invalid_or_orphaned_count += ua.invalid_or_orphaned_count
                    report.skipped_deleted_count += ua.skipped_deleted_count
                    for rk in ua.reconciled_keys:
                        if rk not in report.reconciled_keys:
                            report.reconciled_keys.append(rk)
                    for ik in ua.invalid_keys:
                        if ik not in report.invalid_keys:
                            report.invalid_keys.append(ik)
                    for qp in ua.quarantined_paths:
                        if qp not in report.quarantined_paths:
                            report.quarantined_paths.append(qp)
                    for er in ua.errors:
                        if er not in report.errors:
                            report.errors.append(er)

                report.elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if report.discovered_count > 0 or self.last_reconciliation_report.discovered_count == 0:
                    self.last_reconciliation_report = report
                self.reconciliation_history.append(report)
                if len(self.reconciliation_history) > 32:
                    self.reconciliation_history = self.reconciliation_history[-32:]
                return report
            finally:
                self._in_reconcile = was_in_reconcile

    def reconcile_pending_exports(self) -> int:
        """
        Reconciles any pending committed exports whose initial History SQLite/manifest
        update failed, linking already-saved PNG/EXR/JXR files into History without
        re-encoding or overwriting them or rolling back newer project edits.
        Returns the number of pending exports successfully reconciled.
        """
        self._ensure_startup_reconciliation_settled()
        rep = self.reconcile_pending_exports_detailed(_from_auto_lifecycle=False, force_retry=True)
        with self._lock:
            self._unacknowledged_auto_reconciled_count = 0
            return rep.reconciled_count

    def cleanup_hdr_source(self, capture_id: str) -> int:
        """
        Source-only cleanup: deletes the managed `.exr` HDR source file owned by `capture_id`
        via confined directory-identity-bound unlink BEFORE clearing SQLite/manifest metadata.
        - Refuses mutation if `capture_id` has an unresolved project transaction.
        - Never touches external user files or another capture's assets.
        - If unlink fails (e.g. sharing violation / PermissionError), preserves `has_hdr_source=1`
          and `hdr_source_path` in SQLite and manifest, records `pending_cleanup_failures[capture_id]`,
          and returns `0` so retry can find and remove the original file.
        Returns actual bytes freed.
        """
        freed_bytes = 0
        with self._lock:
            self._check_capture_has_no_unresolved_project_transaction(capture_id)
            cleanup_op_id = secrets.token_hex(6)
            exr_bak_path: Optional[Path] = None
            exr_live_path: Optional[Path] = None
            exr_orig_sha: str = ""
            exr_orig_size: int = 0
            cleanup_journal_path: Optional[Path] = None
            exr_was_unlinked: bool = False
            db_committed: bool = False

            def _cleanup_hdr_temp_artifacts() -> None:
                bak_removed = True
                if exr_bak_path is not None:
                    try:
                        if exr_bak_path.exists():
                            self._safe_unlink_managed_file("exr", exr_bak_path, label="cleanup_hdr_bak_rm")
                    except Exception as _be:
                        bak_removed = False
                        self.pending_cleanup_failures[f"cleanup_bak:{capture_id}"] = str(_be)
                    if exr_bak_path.exists():
                        bak_removed = False
                if cleanup_journal_path is not None and bak_removed:
                    try:
                        if cleanup_journal_path.exists():
                            self._safe_unlink_managed_file("journal", cleanup_journal_path, label="cleanup_hdr_jrn_rm")
                    except Exception as _je:
                        self.pending_cleanup_failures[f"cleanup_jrn:{capture_id}"] = str(_je)

            with self._connect() as conn:
                row = conn.execute(
                    "SELECT has_hdr_source, hdr_source_path, project_manifest_path FROM captures WHERE capture_id = ?",
                    (capture_id,),
                ).fetchone()
                if row is None:
                    return 0
                hdr_p_str = str(row["hdr_source_path"] or "")
                pm_p_str = str(row["project_manifest_path"] or "")
                cleanup_exp_rev = int(self._get_db_only_project_revision(capture_id))
                cleanup_files_meta: List[Dict[str, Any]] = []

                def _ensure_live_exr_intact_or_restore() -> bool:
                    """Verifies live EXR on disk matches `exr_orig_sha`, restoring from verified `.bak` if missing/corrupt."""
                    if exr_live_path is None or not exr_orig_sha:
                        return True
                    try:
                        if (
                            exr_live_path.is_file()
                            and not _is_symlink_or_reparse_point(exr_live_path)
                            and hashlib.sha256(exr_live_path.read_bytes()).hexdigest() == exr_orig_sha
                        ):
                            return True
                    except Exception:
                        pass
                    if exr_bak_path is None or not exr_bak_path.is_file():
                        return False
                    try:
                        bak_bytes = exr_bak_path.read_bytes()
                        if hashlib.sha256(bak_bytes).hexdigest() != exr_orig_sha or len(bak_bytes) != exr_orig_size:
                            return False
                        self._safe_write_managed_bytes_in_dir(
                            ("hdr_sources",),
                            exr_live_path.name,
                            bak_bytes,
                            suffix=".crb.tmp",
                            sync_parent=True,
                            op_label="cleanup_hdr_restore_after_unlink_err",
                        )
                        return (
                            exr_live_path.is_file()
                            and hashlib.sha256(exr_live_path.read_bytes()).hexdigest() == exr_orig_sha
                        )
                    except Exception:
                        return False

                if hdr_p_str:
                    hdr_p = Path(hdr_p_str)
                    if self._is_owned_managed_file(hdr_p, role="exr", capture_id=capture_id):
                        if hdr_p.exists() or _is_symlink_or_reparse_point(hdr_p):
                            if hdr_p.is_file() and not _is_symlink_or_reparse_point(hdr_p):
                                exr_raw = hdr_p.read_bytes()
                                exr_orig_sha = hashlib.sha256(exr_raw).hexdigest()
                                exr_orig_size = len(exr_raw)
                                exr_live_path = hdr_p
                                bak_name = f".{hdr_p.name}.cleanup_{cleanup_op_id}.bak"
                                exr_bak_path = self.hdr_sources_dir / bak_name
                                self._safe_write_managed_bytes_in_dir(
                                    ("hdr_sources",),
                                    bak_name,
                                    exr_raw,
                                    suffix=".cbak.tmp",
                                    sync_parent=True,
                                    op_label="cleanup_hdr_backup",
                                )
                                cleanup_files_meta = [{
                                    "role": "exr",
                                    "live_path": str(hdr_p),
                                    "backup_path": str(exr_bak_path),
                                    "sha256": exr_orig_sha,
                                    "size": exr_orig_size,
                                }]
                                cleanup_journal_path = self._write_cleanup_tx_journal(
                                    cleanup_op_id,
                                    "cleanup_hdr_source",
                                    capture_id,
                                    cleanup_files_meta,
                                    expected_project_revision=cleanup_exp_rev,
                                    manifest_path=pm_p_str,
                                    phase="pre_db_commit",
                                )
                            try:
                                candidate_size = exr_orig_size or (int(hdr_p.stat().st_size) if hdr_p.is_file() else 0)
                                unlinked = self._safe_unlink_managed_file(
                                    "exr",
                                    hdr_p,
                                    label="cleanup_hdr_source",
                                )
                                if hdr_p.exists():
                                    raise OSError(f"HDR source '{hdr_p.name}' still exists after unlink.")
                                exr_was_unlinked = bool(unlinked)
                                freed_bytes = candidate_size if unlinked else 0
                            except UnsafeHistoryPathError:
                                if _ensure_live_exr_intact_or_restore():
                                    _cleanup_hdr_temp_artifacts()
                                raise
                            except Exception as ul_exc:
                                # P0-2: Unlink may have removed the EXR before dir fsync raised EIO.
                                # Verify live EXR on disk, restore from verified backup if missing, and
                                # NEVER delete backup/journal unless the live EXR is verified intact.
                                restored_ok = _ensure_live_exr_intact_or_restore()
                                if restored_ok:
                                    _cleanup_hdr_temp_artifacts()
                                    err_c = (
                                        f"CleanupHdrSourcePending({capture_id}): Failed to unlink/sync '{hdr_p.name}' "
                                        f"({type(ul_exc).__name__}: {ul_exc}); EXR verified intact and SQLite/manifest preserved for retry."
                                    )
                                else:
                                    err_c = (
                                        f"CleanupHdrSourceRecoveryPending({capture_id}): Failed during unlink/sync of '{hdr_p.name}' "
                                        f"({type(ul_exc).__name__}: {ul_exc}) and immediate EXR restore could not complete; "
                                        f"verified backup and cleanup journal preserved for startup recovery."
                                    )
                                self.pending_cleanup_failures[capture_id] = err_c
                                self.history_persistence_errors.append(err_c)
                                return 0
                    elif hdr_p.exists():
                        err_own = (
                            f"CleanupHdrSourceRefused({capture_id}): '{hdr_p}' is not a store-owned managed EXR "
                            f"for this capture; refusing deletion."
                        )
                        self.pending_cleanup_failures[capture_id] = err_own
                        self.history_persistence_errors.append(err_own)
                        raise UnsafeHistoryPathError(err_own)

                try:
                    conn.execute(
                        "UPDATE captures SET has_hdr_source = 0, hdr_source_path = '' WHERE capture_id = ?",
                        (capture_id,),
                    )
                    conn.execute(
                        "UPDATE capture_projects SET hdr_source_path = '', updated_at = ? WHERE capture_id = ?",
                        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), capture_id),
                    )
                    conn.commit()
                    db_committed = True
                except BaseException as db_exc:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    if exr_was_unlinked and exr_live_path is not None and exr_bak_path is not None and exr_bak_path.is_file():
                        try:
                            bak_bytes = exr_bak_path.read_bytes()
                            if hashlib.sha256(bak_bytes).hexdigest() != exr_orig_sha or len(bak_bytes) != exr_orig_size:
                                raise OSError("Verified EXR cleanup backup hash mismatch.")
                            self._safe_write_managed_bytes_in_dir(
                                ("hdr_sources",),
                                exr_live_path.name,
                                bak_bytes,
                                suffix=".crb.tmp",
                                sync_parent=True,
                                op_label="cleanup_hdr_restore_on_db_err",
                            )
                            if hashlib.sha256(exr_live_path.read_bytes()).hexdigest() != exr_orig_sha:
                                raise OSError("Restored EXR hash mismatch after DB error.")
                            _cleanup_hdr_temp_artifacts()
                        except Exception as rb_exc:
                            # Retain verified backup + cleanup journal for startup recovery!
                            err_rb = (
                                f"CleanupHdrSourceRollbackPending({capture_id}): DB update failed ({db_exc}) "
                                f"and EXR restore failed ({rb_exc}); verified backup & cleanup journal preserved."
                            )
                            self.pending_cleanup_failures[capture_id] = err_rb
                            self.history_persistence_errors.append(err_rb)
                    raise

                if db_committed:
                    self.pending_cleanup_failures.pop(capture_id, None)
                    self._entry_memory_cache.pop(capture_id, None)
                    self._stats_dirty = True

            manifest_sync_ok = True
            if db_committed and pm_p_str:
                if cleanup_journal_path is not None:
                    try:
                        cleanup_journal_path = self._write_cleanup_tx_journal(
                            cleanup_op_id,
                            "cleanup_hdr_source",
                            capture_id,
                            cleanup_files_meta,
                            expected_project_revision=cleanup_exp_rev,
                            manifest_path=pm_p_str,
                            phase="post_db_commit_manifest_pending",
                        )
                    except Exception:
                        pass
                pm_p = Path(pm_p_str)
                if self._is_owned_managed_file(pm_p, role="manifest", capture_id=capture_id) and pm_p.is_file():
                    try:
                        manifest = HdrHistoryProjectManifest.from_json(pm_p.read_text(encoding="utf-8"))
                        manifest.hdr_source_path = ""
                        manifest.hdr_source_relpath = ""
                        manifest.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        if _atomic_write_text is _DEFAULT_ATOMIC_WRITE_TEXT:
                            self._safe_write_managed_text("manifest", manifest.to_json(), pm_p)
                        else:
                            self._confine_managed_target_for_io("manifest", pm_p, op_label="free_hdr_manifest")
                            _atomic_write_text(manifest.to_json(), pm_p)
                    except Exception as man_exc:
                        manifest_sync_ok = False
                        err_m = (
                            f"CleanupHdrManifestSyncError({capture_id}): EXR removed and SQLite updated, "
                            f"but manifest update failed ({type(man_exc).__name__}: {man_exc}); "
                            f"cleanup journal retained for startup manifest completion."
                        )
                        self.pending_cleanup_failures[f"manifest:{capture_id}"] = err_m
                        self.history_persistence_errors.append(err_m)

            if db_committed:
                if manifest_sync_ok:
                    _cleanup_hdr_temp_artifacts()
                elif exr_bak_path is not None and exr_bak_path.exists():
                    # SQLite already committed EXR removal; remove only the EXR backup while
                    # retaining the cleanup journal so startup recovery finishes manifest sync.
                    try:
                        self._safe_unlink_managed_file("exr", exr_bak_path, label="cleanup_hdr_bak_rm")
                    except Exception as _be:
                        self.pending_cleanup_failures[f"cleanup_bak:{capture_id}"] = str(_be)
        return freed_bytes

    def cleanup_all_hdr_sources(self, *, keep_favorites: bool = True) -> Tuple[int, int]:
        """Bulk source-only cleanup across History entries, returning `(items_cleaned, bytes_freed)`."""
        with self._lock, self._connect() as conn:
            if keep_favorites:
                rows = conn.execute(
                    "SELECT capture_id FROM captures WHERE has_hdr_source = 1 AND favorite = 0"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT capture_id FROM captures WHERE has_hdr_source = 1"
                ).fetchall()
            cids = [str(r["capture_id"]) for r in rows]

        items_cleaned = 0
        total_freed = 0
        for cid in cids:
            try:
                b = self.cleanup_hdr_source(cid)
            except (ProjectTransactionUnresolvedError, UnsafeHistoryPathError) as exc:
                self.history_persistence_errors.append(
                    f"BulkCleanupHdrSkipped({cid}): {type(exc).__name__}: {exc}"
                )
                continue
            if cid not in self.pending_cleanup_failures:
                items_cleaned += 1
                total_freed += b
        return (items_cleaned, total_freed)

    def delete_variant(
        self,
        capture_id: str,
        variant_id_or_role: int | str,
        *,
        delete_managed_file: bool = True,
    ) -> bool:
        """
        Delete a single export variant row from `capture_variants` without deleting shared
        HDR source data (`hdr_source_path`), the primary SDR card image (`image_path`),
        any external user Save-As file (even if saved under History), or another card's assets.
        If deleting an owned managed variant file fails, preserves the SQLite row for retry.
        """
        with self._lock:
            self._check_capture_has_no_unresolved_project_transaction(capture_id)
            with self._connect() as conn:
                cap_row = conn.execute(
                    "SELECT image_path, hdr_source_path FROM captures WHERE capture_id = ?",
                    (capture_id,),
                ).fetchone()
                if cap_row is None:
                    return False
                primary_img_str = str(cap_row["image_path"] or "")
                shared_hdr_str = str(cap_row["hdr_source_path"] or "")

                if isinstance(variant_id_or_role, int):
                    v_row = conn.execute(
                        "SELECT * FROM capture_variants WHERE capture_id = ? AND variant_id = ?",
                        (capture_id, int(variant_id_or_role)),
                    ).fetchone()
                else:
                    v_row = conn.execute(
                        "SELECT * FROM capture_variants WHERE capture_id = ? AND (variant_role = ? OR file_path = ?) ORDER BY variant_id DESC LIMIT 1",
                        (capture_id, str(variant_id_or_role), str(variant_id_or_role)),
                    ).fetchone()
                if v_row is None:
                    return False

                v_id = int(v_row["variant_id"])
                v_path_str = str(v_row["file_path"] or "")
                v_is_managed = bool(v_row["is_managed"])
                if (
                    delete_managed_file
                    and v_is_managed
                    and v_path_str
                    and v_path_str not in (primary_img_str, shared_hdr_str)
                ):
                    v_path = Path(v_path_str)
                    # Determine exact owned role for this capture
                    matched_role: Optional[str] = None
                    for cand_role in ("preview", "thumbnail", "exr", "manifest"):
                        if self._is_owned_managed_file(v_path, role=cand_role, capture_id=capture_id):
                            matched_role = cand_role
                            break
                    if matched_role is not None and (v_path.exists() or _is_symlink_or_reparse_point(v_path)):
                        try:
                            self._safe_unlink_managed_file(matched_role, v_path, label="delete_variant")
                        except UnsafeHistoryPathError:
                            raise
                        except Exception as dv_exc:
                            err_dv = f"DeleteVariantCleanupPending({capture_id}, variant={v_id}): {type(dv_exc).__name__}: {dv_exc}"
                            self.pending_cleanup_failures[f"variant:{v_id}"] = err_dv
                            self.history_persistence_errors.append(err_dv)
                            return False

                conn.execute("DELETE FROM capture_variants WHERE variant_id = ?", (v_id,))
                conn.commit()
                self.pending_cleanup_failures.pop(f"variant:{v_id}", None)
                variants = self._load_variants_for_capture(conn, capture_id)
                self._entry_memory_cache.pop(capture_id, None)
                self._stats_dirty = True

        self._sync_project_manifest_variants(capture_id, variants)
        return True

    def _resolve_batch_preset_and_slug(
        self,
        preset_or_params: Optional[Any],
        preset_store: Optional[Any] = None,
    ) -> Tuple[Optional[Any], str]:
        from hdrstudio.document import ToneMapParameters
        from hdrstudio.presets import (
            BUILTIN_PRESET_BY_ID,
            BUILTIN_PRESET_BY_NAME_LOWER,
            HdrPresetStore,
            HdrStudioPreset,
        )

        if preset_or_params is None:
            return (None, "project")
        if isinstance(preset_or_params, HdrStudioPreset):
            slug = preset_or_params.preset_id or preset_or_params.name.lower().replace(" ", "_")
            return (preset_or_params.parameters, slug)
        if isinstance(preset_or_params, ToneMapParameters):
            return (preset_or_params, str(preset_or_params.mode))
        if isinstance(preset_or_params, str):
            key = preset_or_params.strip()
            if not key or key.lower() in ("project", "saved", "capture_default"):
                return (None, "project")
            pr = BUILTIN_PRESET_BY_ID.get(key) or BUILTIN_PRESET_BY_NAME_LOWER.get(key.lower())
            if pr is None:
                eff_store = preset_store
                if eff_store is None:
                    try:
                        eff_store = HdrPresetStore(self.root_dir / "hdr_studio_presets.json")
                    except Exception:
                        eff_store = None
                if eff_store is not None:
                    pr = eff_store.get_preset(key)
                    if pr is None:
                        for cand in eff_store.list_all_presets():
                            if cand.name.strip().lower() == key.lower() or cand.preset_id == key:
                                pr = cand
                                break
            if pr is not None:
                return (pr.parameters, pr.preset_id or pr.name.lower().replace(" ", "_"))
            return (None, key.lower().replace(" ", "_"))
        return (None, "project")

    def inspect_batch_reexport_conflicts(
        self,
        capture_ids: Sequence[str],
        destination_dir: Path | str,
        *,
        preset_or_params: Optional[Any] = None,
        export_format: str = "sdr_png",
        naming_pattern: str = "{title}_{preset}",
        allow_ordinary_sdr_copy_fallback: bool = False,
        preset_store: Optional[Any] = None,
    ) -> List[Path]:
        """Pre-check which existing files on disk would be overwritten by a batch re-export."""
        from hdrstudio.export_pipeline import inspect_export_path_conflicts, normalize_export_format

        dest_root = Path(destination_dir).expanduser()
        if not dest_root.exists():
            return []
        raw_fmt = str(export_format or "sdr_png").strip().lower()
        is_jpg_fmt = raw_fmt in ("sdr_jpg", "jpg", "jpeg")
        norm_fmt = "sdr_png" if is_jpg_fmt else normalize_export_format(export_format)
        _override_params, preset_slug = self._resolve_batch_preset_and_slug(preset_or_params, preset_store=preset_store)

        def _sanitize_stem(raw_s: str) -> str:
            cleaned = "".join(ch if (ch.isalnum() or ch in ("-", "_", ".")) else "_" for ch in raw_s.strip())
            while "__" in cleaned:
                cleaned = cleaned.replace("__", "_")
            return cleaned.strip("_.") or "Capture"

        conflicts: List[Path] = []
        for idx, cid in enumerate([str(c) for c in capture_ids if c], 1):
            entry = self.get_entry(cid)
            if entry is None:
                continue
            if not entry.hdr_source_exists and not (
                (norm_fmt == "sdr_png" or is_jpg_fmt) and allow_ordinary_sdr_copy_fallback and entry.resolved_image_path is not None
            ):
                continue
            date_tok = (entry.date_iso.split(" ")[0] if entry.date_iso else "date").replace(":", "-")
            title_base = Path(entry.display_title).stem or entry.capture_id[:12]
            try:
                raw_stem = naming_pattern.format(
                    title=_sanitize_stem(title_base),
                    capture_id=_sanitize_stem(entry.capture_id),
                    preset=_sanitize_stem(preset_slug),
                    date=_sanitize_stem(date_tok),
                    index=f"{idx:03d}",
                )
            except Exception:
                raw_stem = f"{_sanitize_stem(title_base)}_{_sanitize_stem(preset_slug)}_{idx:03d}"
            stem = _sanitize_stem(raw_stem)
            if is_jpg_fmt:
                cand_jpg = dest_root / f"{stem}.jpg"
                if cand_jpg.exists():
                    conflicts.append(cand_jpg)
            else:
                rep = inspect_export_path_conflicts(dest_root / f"{stem}.png", norm_fmt)
                for p in rep.existing_paths:
                    if p not in conflicts:
                        conflicts.append(p)
        return conflicts

    def batch_reexport_captures(
        self,
        capture_ids: Sequence[str],
        destination_dir: Path | str,
        *,
        preset_or_params: Optional[Any] = None,
        export_format: str = "sdr_png",
        naming_pattern: str = "{title}_{preset}",
        conflict_policy: str = "rename",
        include_annotations: bool = True,
        allow_ordinary_sdr_copy_fallback: bool = False,
        record_variants_in_history: bool = True,
        preset_store: Optional[Any] = None,
        per_item_delay_sec: float = 0.0,
        progress_callback: Optional[Callable[[int, int, BatchReExportItemResult], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> BatchReExportSummary:
        """
        Cancellable, memory-bounded Batch Re-Export across selected History captures:
          - Processes preserved HDR `.exr` source data one capture at a time (`release_document_after_export=True`),
            never reusing an old 8-bit SDR thumbnail or PNG for HDR-derived tone mapping.
          - Supports built-in and user-created presets (`HdrPresetStore`, `HdrStudioPreset`, `ToneMapParameters`, or preset ID/name),
            destination folder, export format (`sdr_png`, `sdr_jpg`, `hdr_exr`, `dual_png_exr`, `hdr_jxr`, `dual_png_jxr`),
            naming pattern (`{title}`, `{capture_id}`, `{preset}`, `{date}`, `{index}`),
            conflict policy (`skip`, `rename`, `overwrite`), and optional annotation inclusion.
          - Clearly reports SDR-only / cleaned-source entries as `skipped_no_hdr_source` (unless
            `allow_ordinary_sdr_copy_fallback=True` for `sdr_png` or `sdr_jpg`).
        """
        from hdrstudio.export_pipeline import (
            UnapprovedOverwriteError,
            execute_hdr_studio_export,
            inspect_export_path_conflicts,
            normalize_export_format,
        )

        t_batch_start = time.perf_counter()
        dest_root = Path(destination_dir).expanduser()
        dest_root.mkdir(parents=True, exist_ok=True)
        raw_fmt = str(export_format or "sdr_png").strip().lower()
        is_jpg_fmt = raw_fmt in ("sdr_jpg", "jpg", "jpeg")
        norm_fmt = "sdr_png" if is_jpg_fmt else normalize_export_format(export_format)
        pol = str(conflict_policy or "rename").strip().lower()
        if pol == "auto_rename":
            pol = "rename"
        if pol not in VALID_BATCH_CONFLICT_POLICIES:
            raise ValueError(f"Unsupported batch conflict_policy {conflict_policy!r}; expected one of {VALID_BATCH_CONFLICT_POLICIES}")

        override_params, preset_slug = self._resolve_batch_preset_and_slug(
            preset_or_params,
            preset_store=preset_store,
        )

        ids = [str(cid) for cid in capture_ids if cid]
        total_req = len(ids)
        results: List[BatchReExportItemResult] = []
        exported_cnt = 0
        skipped_no_hdr_cnt = 0
        skipped_conflict_cnt = 0
        cancelled_cnt = 0
        failed_cnt = 0
        was_cancelled = False
        peak_item_bytes = 0

        def _sanitize_stem(raw_s: str) -> str:
            cleaned = "".join(ch if (ch.isalnum() or ch in ("-", "_", ".")) else "_" for ch in raw_s.strip())
            while "__" in cleaned:
                cleaned = cleaned.replace("__", "_")
            return cleaned.strip("_.") or "Capture"

        for idx, cid in enumerate(ids, 1):
            t_item_start = time.perf_counter()
            if cancel_event is not None and cancel_event.is_set():
                was_cancelled = True
                res_item = BatchReExportItemResult(
                    capture_id=cid,
                    title=cid,
                    status="cancelled",
                    error_message="Batch re-export cancelled by user.",
                    elapsed_ms=0.0,
                )
                results.append(res_item)
                cancelled_cnt += 1
                if progress_callback is not None:
                    progress_callback(idx, total_req, res_item)
                continue

            if per_item_delay_sec > 0.0:
                rem_delay = float(per_item_delay_sec)
                while rem_delay > 0.0:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    step_s = min(0.005, rem_delay)
                    time.sleep(step_s)
                    rem_delay -= step_s
                if cancel_event is not None and cancel_event.is_set():
                    was_cancelled = True
                    res_item = BatchReExportItemResult(
                        capture_id=cid,
                        title=cid,
                        status="cancelled",
                        error_message="Batch re-export cancelled by user.",
                        elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                    )
                    results.append(res_item)
                    cancelled_cnt += 1
                    if progress_callback is not None:
                        progress_callback(idx, total_req, res_item)
                    continue

            entry = self.get_entry(cid)
            if entry is None:
                res_item = BatchReExportItemResult(
                    capture_id=cid,
                    title=cid,
                    status="failed",
                    error_message=f"Capture ID '{cid}' not found in History.",
                    elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                )
                results.append(res_item)
                failed_cnt += 1
                if progress_callback is not None:
                    progress_callback(idx, total_req, res_item)
                continue

            date_tok = (entry.date_iso.split(" ")[0] if entry.date_iso else "date").replace(":", "-")
            title_base = Path(entry.display_title).stem or entry.capture_id[:12]
            try:
                raw_stem = naming_pattern.format(
                    title=_sanitize_stem(title_base),
                    capture_id=_sanitize_stem(entry.capture_id),
                    preset=_sanitize_stem(preset_slug),
                    date=_sanitize_stem(date_tok),
                    index=f"{idx:03d}",
                )
            except Exception:
                raw_stem = f"{_sanitize_stem(title_base)}_{_sanitize_stem(preset_slug)}_{idx:03d}"
            stem = _sanitize_stem(raw_stem)

            # Check whether this item has a genuine retained HDR .exr source on disk
            if not entry.hdr_source_exists:
                if (norm_fmt == "sdr_png" or is_jpg_fmt) and allow_ordinary_sdr_copy_fallback and entry.resolved_image_path is not None:
                    ext_suf = ".jpg" if is_jpg_fmt else ".png"
                    fmt_code = "jpg" if is_jpg_fmt else "png"
                    resolved_out: List[Path] = []
                    published_ok = False
                    target_out = None
                    exp_stub_di = None
                    try:
                        target_out, exp_orig_id, exp_stub_di = _batch_reserve_target_for_policy(
                            dest_root, stem, ext_suf, pol
                        )
                        if target_out is None:
                            raise FileExistsError(f"Skipped existing file: {stem}{ext_suf}")
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Cancelled before SDR fallback export.")
                        if is_jpg_fmt:
                            with Image.open(str(entry.resolved_image_path)) as im_src:
                                _atomic_save_pil_jpeg(
                                    im_src.convert("RGB"),
                                    target_out,
                                    conflict_policy=pol,
                                    expected_original_identity=exp_orig_id,
                                    expected_stub_dev_ino=exp_stub_di,
                                    rename_base_stem=stem,
                                    resolved_dest_out=resolved_out,
                                )
                        else:
                            _atomic_copy_file_verified(
                                Path(entry.resolved_image_path),
                                target_out,
                                conflict_policy=pol,
                                expected_original_identity=exp_orig_id,
                                expected_stub_dev_ino=exp_stub_di,
                                rename_base_stem=stem,
                                resolved_dest_out=resolved_out,
                            )
                        published_ok = True
                    except FileExistsError as skip_exc:
                        res_item = BatchReExportItemResult(
                            capture_id=cid,
                            title=entry.display_title,
                            status="skipped_conflict",
                            error_message=str(skip_exc),
                            used_hdr_source=False,
                            elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                        )
                        results.append(res_item)
                        skipped_conflict_cnt += 1
                        if progress_callback is not None:
                            progress_callback(idx, total_req, res_item)
                        continue
                    except InterruptedError as iexc:
                        was_cancelled = True
                        res_item = BatchReExportItemResult(
                            capture_id=cid,
                            title=entry.display_title,
                            status="cancelled",
                            error_message=str(iexc),
                            used_hdr_source=False,
                            elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                        )
                        results.append(res_item)
                        cancelled_cnt += 1
                        if progress_callback is not None:
                            progress_callback(idx, total_req, res_item)
                        continue
                    except Exception as copy_exc:
                        res_item = BatchReExportItemResult(
                            capture_id=cid,
                            title=entry.display_title,
                            status="failed",
                            error_message=f"SDR fallback export failed safely (prior file preserved): {type(copy_exc).__name__}: {copy_exc}",
                            used_hdr_source=False,
                            elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                        )
                        results.append(res_item)
                        failed_cnt += 1
                        if progress_callback is not None:
                            progress_callback(idx, total_req, res_item)
                        continue
                    finally:
                        if not published_ok and target_out is not None:
                            _batch_cleanup_owned_stub(target_out, exp_stub_di)
                    actual_out = resolved_out[0] if resolved_out else target_out
                    if record_variants_in_history:
                        self.upsert_capture_variant(
                            cid,
                            variant_role=f"batch_reexport_sdr_{fmt_code}",
                            format_code=fmt_code,
                            file_path=actual_out,
                            preset_id=preset_slug,
                        )
                    res_item = BatchReExportItemResult(
                        capture_id=cid,
                        title=entry.display_title,
                        status="exported",
                        output_paths=(actual_out,),
                        primary_path=actual_out,
                        used_hdr_source=False,
                        elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                    )
                    results.append(res_item)
                    exported_cnt += 1
                else:
                    res_item = BatchReExportItemResult(
                        capture_id=cid,
                        title=entry.display_title,
                        status="skipped_no_hdr_source",
                        error_message=(
                            "Skipped: capture has no retained HDR float source (.exr); "
                            "Prismwake never re-tone-maps an 8-bit SDR PNG as fake HDR."
                        ),
                        used_hdr_source=False,
                        elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                    )
                    results.append(res_item)
                    skipped_no_hdr_cnt += 1
                if progress_callback is not None:
                    progress_callback(idx, total_req, res_item)
                continue

            # Genuine HDR source path: load 1 capture document, apply preset, export, and immediately release memory
            doc = None
            try:
                doc = self.load_hdr_capture_document(cid)
                item_bytes = int(doc.allocated_bytes)
                peak_item_bytes = max(peak_item_bytes, item_bytes)

                if override_params is not None:
                    doc.tone_map_params = override_params
                if not include_annotations:
                    doc.annotations_snapshot = []

                if is_jpg_fmt:
                    target_jpg, exp_orig_id_j, exp_stub_di_j = _batch_reserve_target_for_policy(
                        dest_root, stem, ".jpg", pol
                    )
                    if target_jpg is None:
                        doc.release()
                        res_item = BatchReExportItemResult(
                            capture_id=cid,
                            title=entry.display_title,
                            status="skipped_conflict",
                            error_message=f"Skipped existing target: {stem}.jpg",
                            used_hdr_source=True,
                            elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                            allocated_item_bytes=item_bytes,
                        )
                        results.append(res_item)
                        skipped_conflict_cnt += 1
                        if progress_callback is not None:
                            progress_callback(idx, total_req, res_item)
                        continue
                    resolved_jpg_out: List[Path] = []
                    published_jpg_ok = False
                    try:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Cancelled before JPEG encode.")
                        from hdrstudio.export_pipeline import prepare_export_scrgb_pixels
                        from hdrstudio.color_science import tone_map_scrgb_to_srgb
                        scrgb_comp = prepare_export_scrgb_pixels(
                            doc,
                            annotations=doc.annotations_snapshot if include_annotations else (),
                            annotation_white_nits=doc.annotation_reference_white_nits,
                            composite_document_annotations=include_annotations,
                        )
                        sdr_u8 = tone_map_scrgb_to_srgb(scrgb_comp, params=doc.tone_map_params)
                        _atomic_save_pil_jpeg(
                            Image.fromarray(sdr_u8, mode="RGB"),
                            target_jpg,
                            conflict_policy=pol,
                            expected_original_identity=exp_orig_id_j,
                            expected_stub_dev_ino=exp_stub_di_j,
                            rename_base_stem=stem,
                            resolved_dest_out=resolved_jpg_out,
                        )
                        published_jpg_ok = True
                    except FileExistsError as skip_jexc:
                        doc.release()
                        res_item = BatchReExportItemResult(
                            capture_id=cid,
                            title=entry.display_title,
                            status="skipped_conflict",
                            error_message=str(skip_jexc),
                            used_hdr_source=True,
                            elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                            allocated_item_bytes=item_bytes,
                        )
                        results.append(res_item)
                        skipped_conflict_cnt += 1
                        if progress_callback is not None:
                            progress_callback(idx, total_req, res_item)
                        continue
                    finally:
                        if not published_jpg_ok:
                            _batch_cleanup_owned_stub(target_jpg, exp_stub_di_j)
                    actual_jpg = resolved_jpg_out[0] if resolved_jpg_out else target_jpg
                    doc.release()
                    if record_variants_in_history:
                        self.upsert_capture_variant(
                            cid,
                            variant_role=f"batch_{preset_slug}_sdr_jpg",
                            format_code="jpg",
                            file_path=actual_jpg,
                            preset_id=preset_slug,
                            tone_map_params=doc.tone_map_params,
                        )
                    res_item = BatchReExportItemResult(
                        capture_id=cid,
                        title=entry.display_title,
                        status="exported",
                        output_paths=(actual_jpg,),
                        primary_path=actual_jpg,
                        used_hdr_source=True,
                        elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                        allocated_item_bytes=item_bytes,
                    )
                    results.append(res_item)
                    exported_cnt += 1
                    if progress_callback is not None:
                        progress_callback(idx, total_req, res_item)
                    continue

                base_target = dest_root / f"{stem}.png"
                conflict_rep = inspect_export_path_conflicts(base_target, norm_fmt)
                if conflict_rep.has_conflicts and pol == "skip":
                    doc.release()
                    res_item = BatchReExportItemResult(
                        capture_id=cid,
                        title=entry.display_title,
                        status="skipped_conflict",
                        error_message=f"Skipped existing target(s): {', '.join(p.name for p in conflict_rep.existing_paths)}",
                        used_hdr_source=True,
                        elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                        allocated_item_bytes=item_bytes,
                    )
                    results.append(res_item)
                    skipped_conflict_cnt += 1
                    if progress_callback is not None:
                        progress_callback(idx, total_req, res_item)
                    continue

                # A target can appear while the image is being prepared.
                pipe_policy = {"overwrite": "overwrite_approved", "rename": "auto_rename", "skip": "fail"}[pol]
                from hdrstudio.export_pipeline import prepare_export_scrgb_pixels
                from hdrstudio.color_science import tone_map_scrgb_to_srgb
                scrgb_for_sdr = prepare_export_scrgb_pixels(
                    doc,
                    annotations=doc.annotations_snapshot if include_annotations else (),
                    annotation_white_nits=doc.annotation_reference_white_nits,
                    composite_document_annotations=include_annotations,
                )
                sdr_u8 = tone_map_scrgb_to_srgb(scrgb_for_sdr, params=doc.tone_map_params)
                exp_res = execute_hdr_studio_export(
                    export_format=norm_fmt,
                    save_dir=dest_root,
                    prefix=stem,
                    sdr_image_obj=sdr_u8,
                    hdr_doc=doc,
                    explicit_base_path=base_target,
                    allow_overwrite=(pol == "overwrite"),
                    conflict_policy=pipe_policy,
                    overwrite_approved_paths=conflict_rep.existing_paths if pol == "overwrite" else None,
                    overwrite_approved_identities=(
                        dict(conflict_rep.existing_file_identities)
                        if pol == "overwrite"
                        else None
                    ),
                    annotations=doc.annotations_snapshot if include_annotations else (),
                    annotation_white_nits=doc.annotation_reference_white_nits,
                    cancel_check=(lambda: cancel_event.is_set()) if cancel_event is not None else None,
                    release_document_after_export=True,
                )
                if not exp_res.ok:
                    rollback_failed = (
                        (not getattr(exp_res, "rollback_succeeded", True))
                        or (getattr(exp_res, "rollback_recovery_record_path", None) is not None)
                    )
                    if (not rollback_failed) and (
                        "cancelled" in (exp_res.error_message or "").lower()
                        or (cancel_event is not None and cancel_event.is_set())
                    ):
                        was_cancelled = True
                        res_item = BatchReExportItemResult(
                            capture_id=cid,
                            title=entry.display_title,
                            status="cancelled",
                            error_message=exp_res.error_message or "Cancelled during export.",
                            used_hdr_source=True,
                            elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                            allocated_item_bytes=item_bytes,
                        )
                        results.append(res_item)
                        cancelled_cnt += 1
                    else:
                        res_item = BatchReExportItemResult(
                            capture_id=cid,
                            title=entry.display_title,
                            status="failed",
                            error_message=exp_res.error_message or "Export failed.",
                            used_hdr_source=True,
                            elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                            allocated_item_bytes=item_bytes,
                        )
                        results.append(res_item)
                        failed_cnt += 1
                else:
                    out_list: List[Path] = []
                    if exp_res.sdr_png_path is not None:
                        out_list.append(exp_res.sdr_png_path)
                        if record_variants_in_history:
                            self.upsert_capture_variant(
                                cid,
                                variant_role=f"batch_{preset_slug}_sdr_png",
                                format_code="png",
                                file_path=exp_res.sdr_png_path,
                                preset_id=preset_slug,
                                tone_map_params=doc.tone_map_params,
                            )
                    if exp_res.hdr_exr_path is not None:
                        out_list.append(exp_res.hdr_exr_path)
                        if record_variants_in_history:
                            self.upsert_capture_variant(
                                cid,
                                variant_role=f"batch_{preset_slug}_hdr_exr",
                                format_code="exr",
                                file_path=exp_res.hdr_exr_path,
                                preset_id=preset_slug,
                                tone_map_params=doc.tone_map_params,
                            )
                    if exp_res.hdr_jxr_path is not None:
                        out_list.append(exp_res.hdr_jxr_path)
                        if record_variants_in_history:
                            self.upsert_capture_variant(
                                cid,
                                variant_role=f"batch_{preset_slug}_hdr_jxr",
                                format_code="jxr",
                                file_path=exp_res.hdr_jxr_path,
                                preset_id=preset_slug,
                                tone_map_params=doc.tone_map_params,
                            )
                    res_item = BatchReExportItemResult(
                        capture_id=cid,
                        title=entry.display_title,
                        status="exported",
                        output_paths=tuple(out_list),
                        primary_path=exp_res.primary_path,
                        used_hdr_source=True,
                        elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                        allocated_item_bytes=item_bytes,
                    )
                    results.append(res_item)
                    exported_cnt += 1
            except InterruptedError as iexc:
                was_cancelled = True
                res_item = BatchReExportItemResult(
                    capture_id=cid,
                    title=entry.display_title,
                    status="cancelled",
                    error_message=str(iexc),
                    used_hdr_source=True,
                    elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                )
                results.append(res_item)
                cancelled_cnt += 1
            except Exception as exc:
                skipped = pol == "skip" and isinstance(exc, UnapprovedOverwriteError)
                res_item = BatchReExportItemResult(
                    capture_id=cid,
                    title=entry.display_title,
                    status="skipped_conflict" if skipped else "failed",
                    error_message=str(exc),
                    used_hdr_source=True,
                    elapsed_ms=(time.perf_counter() - t_item_start) * 1000.0,
                )
                results.append(res_item)
                if skipped:
                    skipped_conflict_cnt += 1
                else:
                    failed_cnt += 1
            finally:
                if doc is not None:
                    try:
                        doc.release()
                    except Exception:
                        pass

            if progress_callback is not None:
                progress_callback(idx, total_req, res_item)

        return BatchReExportSummary(
            total_requested=total_req,
            exported_count=exported_cnt,
            skipped_no_hdr_source_count=skipped_no_hdr_cnt,
            skipped_conflict_count=skipped_conflict_cnt,
            cancelled_count=cancelled_cnt,
            failed_count=failed_cnt,
            results=results,
            cancelled=was_cancelled,
            total_elapsed_ms=(time.perf_counter() - t_batch_start) * 1000.0,
            peak_item_bytes=peak_item_bytes,
        )

    def _set_cached_thumb(self, capture_id: str, pil_thumb: Image.Image) -> None:
        self._thumb_memory_cache[capture_id] = pil_thumb
        self._thumb_memory_cache.move_to_end(capture_id)
        while len(self._thumb_memory_cache) > self._thumb_cache_capacity:
            self._thumb_memory_cache.popitem(last=False)

    def load_thumbnail_pil(self, capture_id: str) -> Optional[Image.Image]:
        with self._lock:
            if capture_id in self._thumb_memory_cache:
                self._thumb_memory_cache.move_to_end(capture_id)
                return self._thumb_memory_cache[capture_id]

            entry = self.get_entry(capture_id)
            if entry is None:
                return None

            tpath = Path(entry.thumbnail_path) if entry.thumbnail_path else None
            if tpath is not None and tpath.is_file():
                try:
                    with Image.open(str(tpath)) as im:
                        thumb = im.convert("RGB")
                    self._set_cached_thumb(capture_id, thumb)
                    return thumb
                except Exception:
                    pass

            src_path = entry.resolved_image_path
            if src_path is not None and src_path.is_file():
                try:
                    with Image.open(str(src_path)) as src_im:
                        thumb = self._generate_thumbnail_pil(src_im.convert("RGB"))
                    if tpath is not None:
                        if _atomic_save_pil_png is _DEFAULT_ATOMIC_SAVE_PIL_PNG:
                            self._safe_write_managed_png("thumbnail", thumb, tpath)
                        else:
                            self._confine_managed_target_for_io("thumbnail", tpath, op_label="regen_thumb")
                            _atomic_save_pil_png(thumb, tpath)
                    self._set_cached_thumb(capture_id, thumb)
                    return thumb
                except Exception:
                    return None
            return None

    def load_full_image_pil(self, capture_id: str) -> Optional[Image.Image]:
        entry = self.get_entry(capture_id)
        if entry is None:
            return None
        src_path = entry.resolved_image_path
        if src_path is None or not src_path.is_file():
            return None
        try:
            with Image.open(str(src_path)) as im:
                return im.convert("RGB")
        except Exception:
            return None

    @staticmethod
    def _row_to_entry(row: sqlite3.Row, variants: Optional[List[HistoryVariantInfo]] = None) -> HistoryEntry:
        keys = row.keys()
        return HistoryEntry(
            capture_id=str(row["capture_id"]),
            timestamp_utc=float(row["timestamp_utc"]),
            date_iso=str(row["date_iso"]),
            image_path=str(row["image_path"]),
            thumbnail_path=str(row["thumbnail_path"]),
            external_save_path=str(row["external_save_path"] or ""),
            width=int(row["width"]),
            height=int(row["height"]),
            file_size_bytes=int(row["file_size_bytes"]),
            favorite=bool(row["favorite"]),
            title=str(row["title"] or ""),
            ocr_available=bool(row["ocr_available"]),
            ocr_text=str(row["ocr_text"] or ""),
            capture_mode=str(row["capture_mode"] or "region"),
            schema_version=int(row["schema_version"] or HISTORY_SCHEMA_VERSION),
            is_hdr_capture=bool(row["is_hdr_capture"]) if "is_hdr_capture" in keys else False,
            has_hdr_source=bool(row["has_hdr_source"]) if "has_hdr_source" in keys else False,
            hdr_source_path=str(row["hdr_source_path"] or "") if "hdr_source_path" in keys else "",
            project_manifest_path=str(row["project_manifest_path"] or "") if "project_manifest_path" in keys else "",
            hdr_capture_uid=str(row["hdr_capture_uid"] or "") if "hdr_capture_uid" in keys else "",
            tone_map_mode=str(row["tone_map_mode"] or "sdr_exact_knee") if "tone_map_mode" in keys else "sdr_exact_knee",
            tone_map_params_json=str(row["tone_map_params_json"] or "{}") if "tone_map_params_json" in keys else "{}",
            source_peak_nits=float(row["source_peak_nits"] or 80.0) if "source_peak_nits" in keys else 80.0,
            sdr_white_nits=float(row["sdr_white_nits"] or 203.0) if "sdr_white_nits" in keys else 203.0,
            monitor_id=str(row["monitor_id"] or "") if "monitor_id" in keys else "",
            color_space=str(row["color_space"] or "sRGB") if "color_space" in keys else "sRGB",
            project_revision=max(1, int(row["project_revision"] or 1)) if "project_revision" in keys else 1,
            variants=list(variants) if variants is not None else [],
        )

    def get_entry(self, capture_id: str) -> Optional[HistoryEntry]:
        self._ensure_startup_reconciliation_settled()
        with self._lock:
            if capture_id in self._entry_memory_cache:
                self._entry_memory_cache.move_to_end(capture_id)
                return self._entry_memory_cache[capture_id]
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM captures WHERE capture_id = ?",
                    (capture_id,),
                ).fetchone()
                if row is None:
                    return None
                variants = self._load_variants_for_capture(conn, capture_id)
                entry = self._row_to_entry(row, variants=variants)
                self._set_cached_entry(entry)
                return entry

    def update_title(self, capture_id: str, new_title: str) -> bool:
        clean = (new_title or "").strip()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE captures SET title = ? WHERE capture_id = ?",
                (clean, capture_id),
            )
            if cur.rowcount <= 0:
                return False
            if self._fts5_supported:
                conn.execute(
                    "UPDATE captures_fts SET title = ? WHERE capture_id = ?",
                    (clean, capture_id),
                )
            conn.commit()
            if capture_id in self._entry_memory_cache:
                self._entry_memory_cache[capture_id].title = clean
            return True

    def set_favorite(self, capture_id: str, favorite: bool) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE captures SET favorite = ? WHERE capture_id = ?",
                (1 if favorite else 0, capture_id),
            )
            conn.commit()
            if cur.rowcount > 0:
                if capture_id in self._entry_memory_cache:
                    self._entry_memory_cache[capture_id].favorite = bool(favorite)
                self._stats_dirty = True
                return True
            return False

    def update_ocr_text(self, capture_id: str, ocr_text: str) -> bool:
        clean = (ocr_text or "").strip()
        avail = 1 if clean else 0
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE captures SET ocr_available = ?, ocr_text = ? WHERE capture_id = ?",
                (avail, clean, capture_id),
            )
            if cur.rowcount <= 0:
                return False
            if self._fts5_supported:
                conn.execute(
                    "UPDATE captures_fts SET ocr_text = ? WHERE capture_id = ?",
                    (clean, capture_id),
                )
            conn.commit()
            if capture_id in self._entry_memory_cache:
                self._entry_memory_cache[capture_id].ocr_available = bool(avail)
                self._entry_memory_cache[capture_id].ocr_text = clean
            self._stats_dirty = True
            return True

    def enqueue_async_ocr_indexing(
        self,
        capture_id: str,
        image_source: Any,
        ocr_callable: Callable[[Image.Image], str],
    ) -> Optional[threading.Thread]:
        if self._shutdown_event.is_set() or not self.enable_ocr_indexing or not capture_id:
            return None
        try:
            pil_copy = _to_pil_rgb(image_source).copy()
        except Exception:
            return None

        def _worker() -> None:
            if not self._bg_ocr_semaphore.acquire(timeout=2.0):
                return
            try:
                if self._shutdown_event.is_set():
                    return
                txt = (ocr_callable(pil_copy) or "").strip()
                if txt and not self._shutdown_event.is_set():
                    self.update_ocr_text(capture_id, txt)
            except Exception:
                pass
            finally:
                self._bg_ocr_semaphore.release()

        t = threading.Thread(
            target=_worker,
            name=f"PrismwakeHistoryOcr-{capture_id[-8:]}",
            daemon=True,
        )
        with self._lock:
            self._bg_ocr_threads = [th for th in self._bg_ocr_threads if th.is_alive()]
            self._bg_ocr_threads.append(t)
        t.start()
        return t

    def wait_for_pending_ocr(self, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._lock:
            threads = list(self._bg_ocr_threads)
        for th in threads:
            rem = max(0.0, deadline - time.monotonic())
            if th.is_alive():
                th.join(timeout=rem)
        with self._lock:
            self._bg_ocr_threads = [th for th in self._bg_ocr_threads if th.is_alive()]
            return len(self._bg_ocr_threads) == 0

    @property
    def shutdown_completed_cleanly(self) -> bool:
        return self._shutdown_completed_cleanly

    @property
    def shutdown_unfinished_workers(self) -> List[str]:
        return list(self._shutdown_unfinished_workers)

    def shutdown(self, timeout: float = 1.0) -> bool:
        """
        Signals all background workers (startup reconciliation and OCR) to stop, joins them
        within the bounded `timeout`, and records any unfinished workers in
        `shutdown_completed_cleanly` / `shutdown_unfinished_workers`.
        """
        self._shutdown_event.set()
        deadline = time.monotonic() + max(0.05, float(timeout))
        unfinished: List[str] = []

        with self._lock:
            reconcile_th = self._startup_reconcile_thread
        if reconcile_th is not None and reconcile_th.is_alive() and threading.current_thread() is not reconcile_th:
            rem = max(0.0, deadline - time.monotonic())
            reconcile_th.join(timeout=rem)
            if reconcile_th.is_alive():
                unfinished.append(reconcile_th.name or "PrismwakeHistoryStartupReconcile")

        rem_ocr = max(0.05, deadline - time.monotonic())
        ocr_done = self.wait_for_pending_ocr(timeout=rem_ocr)
        if not ocr_done:
            with self._lock:
                for th in self._bg_ocr_threads:
                    if th.is_alive():
                        unfinished.append(th.name or "PrismwakeBgOCR")

        with self._lock:
            self._shutdown_unfinished_workers = unfinished
            self._shutdown_completed_cleanly = len(unfinished) == 0
            return self._shutdown_completed_cleanly

    def compute_category_counts(self) -> Dict[str, int]:
        """Returns item counts for `all`, `favorites`, `recent`, and `with_text` in a single query."""
        cutoff = time.time() - (7 * 86400.0)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_cnt,
                    COALESCE(SUM(CASE WHEN favorite = 1 THEN 1 ELSE 0 END), 0) AS fav_cnt,
                    COALESCE(SUM(CASE WHEN timestamp_utc >= ? THEN 1 ELSE 0 END), 0) AS rec_cnt,
                    COALESCE(SUM(CASE WHEN ocr_available = 1 THEN 1 ELSE 0 END), 0) AS ocr_cnt
                FROM captures
                """,
                (cutoff,),
            ).fetchone()
            if row is None:
                return {"all": 0, "favorites": 0, "recent": 0, "recent_7d": 0, "with_text": 0, "with_ocr": 0}
            rec_v = int(row["rec_cnt"] or 0)
            ocr_v = int(row["ocr_cnt"] or 0)
            return {
                "all": int(row["total_cnt"] or 0),
                "favorites": int(row["fav_cnt"] or 0),
                "recent": rec_v,
                "recent_7d": rec_v,
                "with_text": ocr_v,
                "with_ocr": ocr_v,
            }

    def search_entries(
        self,
        query: str = "",
        *,
        filter_mode: str = "all",
        sort_by: str = "newest",
        limit: int = 500,
    ) -> List[HistoryEntry]:
        q = (query or "").strip()
        sort_clauses = {
            "newest": "c.timestamp_utc DESC",
            "oldest": "c.timestamp_utc ASC",
            "largest": "c.file_size_bytes DESC, c.timestamp_utc DESC",
            "smallest": "c.file_size_bytes ASC, c.timestamp_utc DESC",
            "favorites_first": "c.favorite DESC, c.timestamp_utc DESC",
        }
        order_sql = sort_clauses.get(sort_by, "c.timestamp_utc DESC")

        where_parts: List[str] = []
        params: List[Any] = []

        if filter_mode == "favorites":
            where_parts.append("c.favorite = 1")
        elif filter_mode == "with_text":
            where_parts.append("c.ocr_available = 1")
        elif filter_mode == "recent":
            cutoff = time.time() - (7 * 86400.0)
            where_parts.append("c.timestamp_utc >= ?")
            params.append(cutoff)

        self._ensure_startup_reconciliation_settled()
        with self._lock, self._connect() as conn:
            if q:
                like_pat = f"%{q}%"
                where_parts.append(
                    "(c.title LIKE ? OR c.date_iso LIKE ? OR c.image_path LIKE ? "
                    "OR c.external_save_path LIKE ? OR c.ocr_text LIKE ?)"
                )
                params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])

            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            sql = f"SELECT c.* FROM captures c {where_sql} ORDER BY {order_sql} LIMIT ?"
            params.append(max(1, int(limit)))
            rows = conn.execute(sql, tuple(params)).fetchall()
            if not rows:
                return []

            cids = [str(r["capture_id"]) for r in rows]
            variants_by_cid: Dict[str, List[HistoryVariantInfo]] = {cid: [] for cid in cids}
            placeholders = ",".join("?" for _ in cids)
            v_rows = conn.execute(
                f"SELECT * FROM capture_variants WHERE capture_id IN ({placeholders}) ORDER BY variant_id ASC",
                tuple(cids),
            ).fetchall()
            for vr in v_rows:
                vcid = str(vr["capture_id"])
                if vcid in variants_by_cid:
                    vr_keys = vr.keys()
                    variants_by_cid[vcid].append(
                        HistoryVariantInfo(
                            variant_id=int(vr["variant_id"]),
                            capture_id=vcid,
                            variant_role=str(vr["variant_role"] or "sdr_png"),
                            format_code=str(vr["format_code"] or "png"),
                            file_path=str(vr["file_path"] or ""),
                            file_size_bytes=int(vr["file_size_bytes"] or 0),
                            width=int(vr["width"] or 0),
                            height=int(vr["height"] or 0),
                            is_managed=bool(vr["is_managed"]),
                            preset_id=str(vr["preset_id"] or ""),
                            tone_map_params_json=str(vr["tone_map_params_json"] or "{}"),
                            created_at=str(vr["created_at"] or ""),
                            annotations_json=str(vr["annotations_json"] or "[]") if "annotations_json" in vr_keys else "[]",
                            annotation_white_nits=float(vr["annotation_white_nits"] or 203.0) if "annotation_white_nits" in vr_keys else 203.0,
                        )
                    )

            entries = [
                self._row_to_entry(r, variants=variants_by_cid.get(str(r["capture_id"]), []))
                for r in rows
            ]
            for e in entries:
                self._set_cached_entry(e)
            return entries

    def _is_owned_managed_file(
        self,
        candidate: Path | str,
        *,
        role: str,
        capture_id: Optional[str] = None,
    ) -> bool:
        """
        Strictly verifies that `candidate` is a regular file owned by this History store under
        the exact managed directory for `role` (`preview`, `thumbnail`, `exr`, `manifest`,
        `receipt`, `journal`), with verified directory identity, no symlink/reparse traversal,
        and (when `capture_id` is given) matching capture filename ownership so user Save-As
        files or another card's assets are never claimed or deleted.
        """
        try:
            raw_s = str(candidate or "").strip()
            if not raw_s:
                return False
            self._verify_root_and_db_sidecars_safe()
            exp_dir, rel_parts = self._managed_dir_for_write_role(role)
            verified_dir = self._validate_managed_subdir(rel_parts, require_exists=True)
            resolved = self._resolve_and_confine_managed_path(raw_s, exp_dir, label=f"owned[{role}]")
            if resolved.parent != verified_dir:
                return False
            self._validate_managed_basename(resolved.name, label=f"owned[{role}]")
            if _is_symlink_or_reparse_point(resolved):
                return False
            if capture_id is not None:
                cid = str(capture_id).strip()
                if not cid:
                    return False
                allowed = {p.name for p in self._allowed_managed_live_paths_for_role(cid, role)} if role in ("preview", "thumbnail", "exr", "manifest") else set()
                if allowed:
                    # Also allow capture_id-prefixed managed files (e.g. legacy or variant names under role dir)
                    if resolved.name not in allowed and not resolved.name.startswith(f"{cid}_") and not resolved.name.startswith(f"{cid}."):
                        return False
                elif role == "thumbnail":
                    if not resolved.name.endswith("_thumb.png"):
                        return False
            return True
        except Exception:
            return False

    def _is_managed_path(self, candidate: Path) -> bool:
        """
        Hardened managed-path predicate: never trusts the resolved destination of a symlinked
        managed directory; requires verified root + subdir identity and direct containment.
        """
        for role in ("preview", "thumbnail", "exr", "manifest"):
            if self._is_owned_managed_file(candidate, role=role):
                return True
        return False

    def delete_entry(self, capture_id: str) -> bool:
        return self.delete_entries([capture_id]) > 0

    def delete_entries(self, capture_ids: Sequence[str]) -> int:
        """
        Deletes one or more History entries and their store-owned managed files:
          - Refuses to mutate captures with unresolved project transactions (`ProjectTransactionUnresolvedError`).
          - Uses ownership-checked, directory-identity-bound `_safe_unlink_managed_file` per role.
          - Never deletes external user Save-As exports (even if inside History) or another capture's assets.
          - If any owned managed file fails to unlink (e.g. PermissionError), preserves the SQLite row
            and records `pending_cleanup_failures[cid]` so retry can complete deletion cleanly.
        """
        ids = [str(cid) for cid in capture_ids if cid]
        if not ids:
            return 0

        deleted_count = 0
        rkeys_to_clear: List[str] = []
        with self._lock:
            for cid in ids:
                self._check_capture_has_no_unresolved_project_transaction(cid)

            with self._connect() as conn:
                for cid in ids:
                    row = conn.execute(
                        "SELECT image_path, thumbnail_path, hdr_source_path, project_manifest_path, hdr_capture_uid FROM captures WHERE capture_id = ?",
                        (cid,),
                    ).fetchone()
                    del_uid = str(row["hdr_capture_uid"] or "") if row is not None else ""
                    if row is None:
                        self._deleted_capture_ids.add(cid)
                        conn.execute(
                            "INSERT OR REPLACE INTO deleted_captures(capture_id, hdr_capture_uid, deleted_at) VALUES (?, ?, ?)",
                            (cid, del_uid, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                        )
                        for rkey, rec in list(self._pending_export_receipts.items()):
                            if rec.capture_id == cid:
                                rkeys_to_clear.append(rkey)
                        continue

                    v_rows = conn.execute(
                        "SELECT file_path, is_managed FROM capture_variants WHERE capture_id = ?",
                        (cid,),
                    ).fetchall()
                    role_targets: List[Tuple[str, Path]] = []
                    for r_name, col_key in (
                        ("preview", "image_path"),
                        ("thumbnail", "thumbnail_path"),
                        ("exr", "hdr_source_path"),
                        ("manifest", "project_manifest_path"),
                    ):
                        p_str = str(row[col_key] or "").strip()
                        if p_str:
                            p_obj = Path(p_str)
                            if self._is_owned_managed_file(p_obj, role=r_name, capture_id=cid):
                                role_targets.append((r_name, p_obj))
                    for vr in v_rows:
                        if not bool(vr["is_managed"]):
                            continue
                        vp_str = str(vr["file_path"] or "").strip()
                        if not vp_str:
                            continue
                        vp_obj = Path(vp_str)
                        for r_name in ("preview", "thumbnail", "exr", "manifest"):
                            if self._is_owned_managed_file(vp_obj, role=r_name, capture_id=cid):
                                if (r_name, vp_obj) not in role_targets:
                                    role_targets.append((r_name, vp_obj))
                                break

                    del_op_id = secrets.token_hex(6)
                    del_backups: List[Tuple[str, Path, Path, str, int]] = []  # (role, live_p, bak_p, sha, size)
                    del_journal_entries: List[Dict[str, Any]] = []
                    for r_name, p_obj in role_targets:
                        if p_obj.is_file() and not _is_symlink_or_reparse_point(p_obj):
                            _exp_d, _rel_parts = self._managed_dir_for_write_role(r_name)
                            _raw = p_obj.read_bytes()
                            _sha = hashlib.sha256(_raw).hexdigest()
                            _sz = len(_raw)
                            _bak_name = f".{p_obj.name}.cleanup_{del_op_id}.bak"
                            _bak_p = _exp_d / _bak_name
                            self._safe_write_managed_bytes_in_dir(
                                _rel_parts,
                                _bak_name,
                                _raw,
                                suffix=".dbak.tmp",
                                sync_parent=True,
                                op_label=f"delete_entries_bak_{r_name}",
                            )
                            del_backups.append((r_name, p_obj, _bak_p, _sha, _sz))
                            del_journal_entries.append({
                                "role": r_name,
                                "live_path": str(p_obj),
                                "backup_path": str(_bak_p),
                                "sha256": _sha,
                                "size": _sz,
                            })
                    del_jrn_path: Optional[Path] = None
                    if del_journal_entries:
                        del_jrn_path = self._write_cleanup_tx_journal(
                            del_op_id,
                            "delete_entry",
                            cid,
                            del_journal_entries,
                            expected_project_revision=int(self._get_db_only_project_revision(cid)),
                            phase="pre_db_commit",
                        )

                    def _restore_del_backups(items_to_restore: List[Tuple[str, Path, Path, str, int]]) -> bool:
                        all_restored = True
                        for _rr, _lp, _bp, _rsha, _rsz in reversed(items_to_restore):
                            try:
                                if _lp.is_file() and hashlib.sha256(_lp.read_bytes()).hexdigest() == _rsha:
                                    continue
                                _rb = _bp.read_bytes()
                                if hashlib.sha256(_rb).hexdigest() != _rsha or len(_rb) != _rsz:
                                    raise OSError(f"Backup '{_bp.name}' hash mismatch.")
                                _ed, _rp = self._managed_dir_for_write_role(_rr)
                                self._safe_write_managed_bytes_in_dir(
                                    _rp,
                                    _lp.name,
                                    _rb,
                                    suffix=".drb.tmp",
                                    sync_parent=True,
                                    op_label=f"delete_entries_restore_{_rr}",
                                )
                                if hashlib.sha256(_lp.read_bytes()).hexdigest() != _rsha:
                                    raise OSError(f"Restored '{_lp.name}' hash mismatch.")
                            except Exception as _rexc:
                                all_restored = False
                                self.history_persistence_errors.append(
                                    f"DeleteEntryRestorePending({cid}, {_rr}): {_rexc}"
                                )
                        return all_restored

                    def _cleanup_del_temp(backups_list: List[Tuple[str, Path, Path, str, int]], jrn_p: Optional[Path]) -> None:
                        all_baks_removed = True
                        for _rr, _lp, _bp, _rsha, _rsz in backups_list:
                            try:
                                if _bp.exists():
                                    self._safe_unlink_managed_file(_rr, _bp, label="delete_entries_bak_rm")
                            except Exception as _be:
                                all_baks_removed = False
                                self.pending_cleanup_failures[f"del_bak:{cid}:{_rr}"] = str(_be)
                            if _bp.exists():
                                all_baks_removed = False
                        if jrn_p is not None and all_baks_removed:
                            try:
                                if jrn_p.exists():
                                    self._safe_unlink_managed_file("journal", jrn_p, label="delete_entries_jrn_rm")
                            except Exception as _je:
                                self.pending_cleanup_failures[f"del_jrn:{cid}"] = str(_je)

                    unlink_failed = False
                    unlinked_targets: List[Tuple[str, Path]] = []
                    for r_name, p_obj in role_targets:
                        if p_obj.exists() or _is_symlink_or_reparse_point(p_obj):
                            try:
                                self._safe_unlink_managed_file(r_name, p_obj, label="delete_entries")
                                unlinked_targets.append((r_name, p_obj))
                            except UnsafeHistoryPathError:
                                if _restore_del_backups(del_backups):
                                    _cleanup_del_temp(del_backups, del_jrn_path)
                                raise
                            except Exception as ul_exc:
                                unlink_failed = True
                                err_d = (
                                    f"DeleteEntryCleanupPending({cid}, {r_name}): Failed to unlink '{p_obj.name}' "
                                    f"({type(ul_exc).__name__}: {ul_exc}); previously unlinked files restored and row preserved for retry."
                                )
                                self.pending_cleanup_failures[cid] = err_d
                                self.history_persistence_errors.append(err_d)
                                if _restore_del_backups(del_backups):
                                    _cleanup_del_temp(del_backups, del_jrn_path)
                                break

                    if unlink_failed:
                        continue

                    try:
                        conn.execute(
                            "INSERT OR REPLACE INTO deleted_captures(capture_id, hdr_capture_uid, deleted_at) VALUES (?, ?, ?)",
                            (cid, del_uid, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                        )
                        conn.execute("DELETE FROM capture_variants WHERE capture_id = ?", (cid,))
                        conn.execute("DELETE FROM capture_projects WHERE capture_id = ?", (cid,))
                        conn.execute("DELETE FROM captures WHERE capture_id = ?", (cid,))
                        if self._fts5_supported:
                            conn.execute("DELETE FROM captures_fts WHERE capture_id = ?", (cid,))
                        conn.commit()
                    except BaseException as db_del_exc:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        if _restore_del_backups(del_backups):
                            _cleanup_del_temp(del_backups, del_jrn_path)
                        raise db_del_exc

                    _cleanup_del_temp(del_backups, del_jrn_path)
                    self._deleted_capture_ids.add(cid)
                    if del_uid:
                        self._deleted_hdr_capture_uids.add(del_uid)
                    for rkey, rec in list(self._pending_export_receipts.items()):
                        if rec.capture_id == cid or (del_uid and rec.hdr_capture_uid == del_uid):
                            rkeys_to_clear.append(rkey)
                    self.pending_cleanup_failures.pop(cid, None)
                    self._thumb_memory_cache.pop(cid, None)
                    self._entry_memory_cache.pop(cid, None)
                    deleted_count += 1
                self._stats_dirty = True
            for rkey in rkeys_to_clear:
                self.clear_pending_export_receipt(rkey)
        return deleted_count

    def clear_history(self, keep_favorites: bool = False) -> int:
        with self._lock, self._connect() as conn:
            if keep_favorites:
                rows = conn.execute("SELECT capture_id FROM captures WHERE favorite = 0").fetchall()
            else:
                rows = conn.execute("SELECT capture_id FROM captures").fetchall()
            ids = [str(r["capture_id"]) for r in rows]
        safe_ids = [cid for cid in ids if cid not in self.unresolved_project_transactions]
        return self.delete_entries(safe_ids)

    def clear_thumbnail_cache(self) -> int:
        removed = 0
        with self._lock:
            self._thumb_memory_cache.clear()
            try:
                thumb_dir_safe = self._validate_managed_subdir(("thumbnails",), require_exists=True)
            except ValueError as exc:
                raise UnsafeHistoryPathError(str(exc)) from exc
            for p in thumb_dir_safe.glob("*_thumb.png"):
                if self._is_owned_managed_file(p, role="thumbnail"):
                    try:
                        if self._safe_unlink_managed_file("thumbnail", p, label="clear_thumbnail_cache"):
                            removed += 1
                    except UnsafeHistoryPathError:
                        raise
                    except Exception as tc_exc:
                        self.history_persistence_errors.append(
                            f"ClearThumbnailCacheError({p.name}): {type(tc_exc).__name__}: {tc_exc}"
                        )
            self._stats_dirty = True
        return removed

    def _entry_total_managed_bytes(self, row: sqlite3.Row) -> int:
        base_sz = int(row["file_size_bytes"] or 0)
        hdr_p_str = str(row["hdr_source_path"] or "") if "hdr_source_path" in row.keys() else ""
        pm_p_str = str(row["project_manifest_path"] or "") if "project_manifest_path" in row.keys() else ""
        extra = 0
        for p_str in (hdr_p_str, pm_p_str):
            if p_str:
                try:
                    p = Path(p_str)
                    if self._is_managed_path(p) and p.is_file():
                        extra += int(p.stat().st_size)
                except Exception:
                    pass
        return base_sz + extra

    def enforce_retention_limits(self) -> int:
        removed_ids: List[str] = []
        with self._lock, self._connect() as conn:
            if self.max_age_days > 0:
                cutoff = time.time() - (self.max_age_days * 86400.0)
                old_rows = conn.execute(
                    "SELECT capture_id FROM captures WHERE favorite = 0 AND timestamp_utc < ?",
                    (cutoff,),
                ).fetchall()
                removed_ids.extend(str(r["capture_id"]) for r in old_rows)

        if removed_ids:
            self.delete_entries(removed_ids)
            removed_ids.clear()

        with self._lock, self._connect() as conn:
            all_rows = conn.execute(
                "SELECT capture_id, favorite, file_size_bytes, hdr_source_path, project_manifest_path FROM captures ORDER BY favorite ASC, timestamp_utc ASC"
            ).fetchall()
            excess_count = len(all_rows) - self.max_items
            if excess_count > 0:
                to_drop = [str(r["capture_id"]) for r in all_rows[:excess_count]]
                removed_ids.extend(to_drop)

        if removed_ids:
            self.delete_entries(removed_ids)
            removed_ids.clear()

        with self._lock, self._connect() as conn:
            max_bytes = int(self.max_storage_mb * 1024 * 1024)
            all_rows = conn.execute(
                "SELECT capture_id, file_size_bytes, hdr_source_path, project_manifest_path FROM captures ORDER BY favorite ASC, timestamp_utc ASC"
            ).fetchall()
            row_sizes = [(str(r["capture_id"]), self._entry_total_managed_bytes(r)) for r in all_rows]
            total_bytes = sum(sz for _, sz in row_sizes)
            idx = 0
            while total_bytes > max_bytes and idx < len(row_sizes):
                total_bytes -= row_sizes[idx][1]
                removed_ids.append(row_sizes[idx][0])
                idx += 1

        if removed_ids:
            safe_ret_ids = [cid for cid in removed_ids if cid not in self.unresolved_project_transactions]
            return self.delete_entries(safe_ret_ids)
        return 0

    def compute_storage_stats(self) -> HistoryStorageStats:
        with self._lock:
            if not self._stats_dirty and self._cached_stats is not None:
                return self._cached_stats

            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_cnt,
                        COALESCE(SUM(CASE WHEN favorite = 1 THEN 1 ELSE 0 END), 0) AS fav_cnt,
                        COALESCE(SUM(CASE WHEN ocr_available = 1 THEN 1 ELSE 0 END), 0) AS ocr_cnt,
                        COALESCE(SUM(CASE WHEN is_hdr_capture = 1 THEN 1 ELSE 0 END), 0) AS hdr_cnt,
                        COALESCE(SUM(CASE WHEN has_hdr_source = 1 THEN 1 ELSE 0 END), 0) AS proj_cnt,
                        COALESCE(SUM(file_size_bytes), 0) AS img_bytes
                    FROM captures
                    """
                ).fetchone()
                total_items = int(row["total_cnt"] or 0) if row else 0
                fav_items = int(row["fav_cnt"] or 0) if row else 0
                ocr_items = int(row["ocr_cnt"] or 0) if row else 0
                hdr_items = int(row["hdr_cnt"] or 0) if row else 0
                proj_items = int(row["proj_cnt"] or 0) if row else 0
                img_bytes = int(row["img_bytes"] or 0) if row else 0

            thumb_bytes = 0
            if self.thumbnails_dir.is_dir():
                for p in self.thumbnails_dir.glob("*.png"):
                    try:
                        thumb_bytes += int(p.stat().st_size)
                    except Exception:
                        pass

            hdr_src_bytes = 0
            if self.hdr_sources_dir.is_dir():
                for p in self.hdr_sources_dir.glob("*.exr"):
                    try:
                        hdr_src_bytes += int(p.stat().st_size)
                    except Exception:
                        pass

            proj_bytes = 0
            if self.projects_dir.is_dir():
                for p in self.projects_dir.glob("*.json"):
                    try:
                        proj_bytes += int(p.stat().st_size)
                    except Exception:
                        pass

            db_bytes = 0
            if self.db_path.is_file():
                try:
                    db_bytes = int(self.db_path.stat().st_size)
                except Exception:
                    pass

            stats = HistoryStorageStats(
                total_items=total_items,
                favorite_items=fav_items,
                ocr_indexed_items=ocr_items,
                managed_images_bytes=img_bytes,
                thumbnails_bytes=thumb_bytes,
                database_bytes=db_bytes,
                total_bytes=img_bytes + thumb_bytes + hdr_src_bytes + proj_bytes + db_bytes,
                root_dir=self.root_dir,
                hdr_sources_bytes=hdr_src_bytes,
                projects_bytes=proj_bytes,
                hdr_items_count=hdr_items,
                editable_project_items_count=proj_items,
            )
            self._cached_stats = stats
            self._stats_dirty = False
            return stats


# =============================================================================
# FRUTIGER AQUA GALLERY UI & SHARED DESIGN SYSTEM BRIDGE
# =============================================================================

_REGISTERED_TOOLKIT: Dict[str, Any] = {}


def register_history_aqua_toolkit(**components: Any) -> None:
    """Allows `Prismwake.py` to register its shared Frutiger Aqua components directly."""
    _REGISTERED_TOOLKIT.update(components)


def _resolve_prismwake_toolkit() -> Dict[str, Any]:
    """Resolves `AeroGelButton`, `AeroAnimationDirector`, `AquaOpticalFieldRenderer`, and glass painters."""
    if _REGISTERED_TOOLKIT:
        return _REGISTERED_TOOLKIT
    pw_mod = sys.modules.get("Prismwake")
    if pw_mod is not None and getattr(pw_mod, "HAS_QT", False):
        for name in (
            "AeroGelButton",
            "AeroAnimationDirector",
            "AquaOpticalFieldRenderer",
            "draw_frutiger_glass_base",
            "draw_frutiger_glass_Dynamic_Overlay",
            "draw_frutiger_glass_panel",
        ):
            val = getattr(pw_mod, name, None)
            if val is not None:
                _REGISTERED_TOOLKIT[name] = val
    return _REGISTERED_TOOLKIT


if HAS_QT:
    class _FallbackGelButton(QPushButton):
        """
        Standalone Frutiger Aqua 3D Gel Capsule Button used only when `HistoryWindow` is
        instantiated in isolation without `Prismwake` imported. When `Prismwake` is imported,
        `create_aqua_gel_button()` returns genuine `Prismwake.AeroGelButton` instances.
        """
        PALETTES = {
            "glass": (
                QColor(65, 165, 225, 165),
                QColor(22, 90, 150, 185),
                QColor(90, 225, 255, 205),
                QColor(185, 245, 255, 210),
            ),
            "aqua_active": (
                QColor(35, 185, 255, 240),
                QColor(0, 110, 215, 248),
                QColor(115, 255, 245, 255),
                QColor(235, 255, 255, 250),
            ),
            "emerald": (
                QColor(70, 225, 115, 238),
                QColor(14, 150, 58, 245),
                QColor(155, 255, 130, 255),
                QColor(220, 255, 220, 245),
            ),
            "sapphire": (
                QColor(55, 170, 255, 238),
                QColor(0, 95, 210, 248),
                QColor(110, 240, 255, 255),
                QColor(215, 250, 255, 245),
            ),
            "ruby": (
                QColor(255, 105, 95, 238),
                QColor(195, 28, 28, 245),
                QColor(255, 165, 135, 255),
                QColor(255, 225, 225, 240),
            ),
        }

        def __init__(self, text: str, variant: str = "glass", parent: Optional[QWidget] = None) -> None:
            super().__init__(text, parent)
            self.variant = variant
            self._hovered = False
            self._hover_progress: float = 0.0
            self._jelly_strain: float = 0.0
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setMinimumHeight(32)

        def reset_animation_state(self) -> None:
            self._hover_progress = 0.0
            self._jelly_strain = 0.0
            self.update()

        def paintEvent(self, _event: Any) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rc = QRectF(self.rect()).adjusted(2.5, 2.0, -2.5, -2.0)
            rad = rc.height() * 0.5
            pal_key = "aqua_active" if (self.isCheckable() and self.isChecked()) else self.variant
            top_c, mid_c, bot_c, bdr_c = self.PALETTES.get(pal_key, self.PALETTES["glass"])
            grad = QLinearGradient(rc.topLeft(), rc.bottomLeft())
            grad.setColorAt(0.0, top_c)
            grad.setColorAt(0.55, mid_c)
            grad.setColorAt(1.0, bot_c)
            painter.setBrush(QBrush(grad))
            painter.setPen(QPen(bdr_c, 1.3))
            painter.drawRoundedRect(rc, rad, rad)
            cap = QRectF(rc.left() + 3.0, rc.top() + 1.5, max(2.0, rc.width() - 6.0), rc.height() * 0.42)
            cgrad = QLinearGradient(cap.topLeft(), cap.bottomLeft())
            cgrad.setColorAt(0.0, QColor(255, 255, 255, 155))
            cgrad.setColorAt(1.0, QColor(255, 255, 255, 8))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(cgrad))
            painter.drawRoundedRect(cap, cap.height() * 0.5, cap.height() * 0.5)
            painter.setPen(QColor(255, 255, 255, 248 if self.isEnabled() else 120))
            painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            painter.drawText(rc, Qt.AlignmentFlag.AlignCenter, self.text())
            painter.end()


    def create_aqua_gel_button(
        text: str,
        *,
        variant: str = "glass",
        parent: Optional[QWidget] = None,
        checkable: bool = False,
        tooltip: str = "",
        min_height: int = 32,
    ) -> QPushButton:
        tk = _resolve_prismwake_toolkit()
        btn_cls = tk.get("AeroGelButton", _FallbackGelButton)
        btn = btn_cls(text, variant=variant, parent=parent)
        btn.setMinimumHeight(min_height)
        if checkable:
            btn.setCheckable(True)
        if tooltip:
            btn.setToolTip(tooltip)
        return btn


    class AquaGlassPanel(QFrame):
        """
        Translucent Frutiger Aqua glass container panel used for the Header Bar,
        Left Filter & Storage Sidebar, Center Gallery Well, Right Inspector Panel,
        and Recognized Text (OCR) Card.
        Caches its static glass base pixmap per size/theme/transparency so child
        widget updates only blit the dirty sub-rectangle.
        """

        def __init__(
            self,
            parent: Optional[QWidget] = None,
            *,
            radius: float = 16.0,
            tint_style: str = "aqua",
            deep_veil_alpha: int = 92,
        ) -> None:
            super().__init__(parent)
            self._radius = float(radius)
            self._tint_style = str(tint_style)
            self._deep_veil_alpha = int(deep_veil_alpha)
            self._cached_pix: Optional[QPixmap] = None
            self._cached_key: Any = None
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        def invalidate_glass_cache(self) -> None:
            self._cached_pix = None
            self._cached_key = None
            self.update()

        def resizeEvent(self, event: Any) -> None:
            self._cached_pix = None
            super().resizeEvent(event)

        def paintEvent(self, event: Any) -> None:
            w = max(1, self.width())
            h = max(1, self.height())
            tk = _resolve_prismwake_toolkit()
            director_cls = tk.get("AeroAnimationDirector")
            director = director_cls.instance() if director_cls is not None else None
            theme_key = getattr(director, "theme", "ocean_current") if director is not None else "ocean_current"
            trans_val = getattr(director, "transparency", 72) if director is not None else 72
            cache_key = (w, h, theme_key, trans_val, self._tint_style, self._deep_veil_alpha)

            if self._cached_pix is None or self._cached_key != cache_key:
                pm = QPixmap(w, h)
                pm.fill(Qt.GlobalColor.transparent)
                p = QPainter(pm)
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                rc = QRectF(1.5, 1.5, float(w) - 3.0, float(h) - 3.0)
                draw_panel = tk.get("draw_frutiger_glass_panel")
                if draw_panel is not None and self._tint_style in ("aqua", "dialog"):
                    draw_panel(
                        p,
                        rc,
                        radius=self._radius,
                        frosted_pixmap=None,
                        tint_style=self._tint_style,
                        t_sec=0.0,
                        intensity_scale=0.0,
                    )
                    if self._deep_veil_alpha > 0:
                        vpath = QPainterPath()
                        vpath.addRoundedRect(rc.adjusted(1.5, 1.5, -1.5, -1.5), max(2.0, self._radius - 1.5), max(2.0, self._radius - 1.5))
                        p.fillPath(vpath, QColor(3, 18, 38, self._deep_veil_alpha))
                else:
                    th_spec = get_history_aqua_theme_spec(theme_key)
                    path = QPainterPath()
                    path.addRoundedRect(rc, self._radius, self._radius)
                    if self._tint_style == "well":
                        grad = QLinearGradient(rc.topLeft(), rc.bottomLeft())
                        grad.setColorAt(0.0, QColor(3, 14, 28, 228))
                        grad.setColorAt(1.0, QColor(5, 22, 44, 238))
                        p.fillPath(path, QBrush(grad))
                    else:
                        dt_r, dt_g, dt_b = th_spec["dialog_top_rgb"]
                        db_r, db_g, db_b = th_spec["dialog_bot_rgb"]
                        grad = QLinearGradient(rc.topLeft(), rc.bottomLeft())
                        grad.setColorAt(0.0, QColor(dt_r, dt_g, dt_b, 175))
                        grad.setColorAt(1.0, QColor(db_r, db_g, db_b, 195))
                        p.fillPath(path, QBrush(grad))
                    b_r, b_g, b_b = th_spec["border_rgb"]
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(QColor(b_r, b_g, b_b, 155), 1.2))
                    p.drawRoundedRect(rc, self._radius, self._radius)
                p.end()
                self._cached_pix = pm
                self._cached_key = cache_key

            painter = QPainter(self)
            dirty_rc = event.rect()
            if self._cached_pix is not None:
                painter.drawPixmap(dirty_rc, self._cached_pix, dirty_rc)
            painter.end()


    class AquaStorageMeterBar(QWidget):
        """Custom-painted Frutiger Aqua 3D Liquid Gel Capacity Meter Bar."""

        def __init__(self, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._ratio: float = 0.0
            self._label_text: str = "0%"
            self.setFixedHeight(20)

        def set_usage(self, ratio: float, label_text: str = "") -> None:
            self._ratio = max(0.0, min(1.0, float(ratio)))
            self._label_text = str(label_text or f"{int(round(self._ratio * 100))}%")
            self.update()

        def paintEvent(self, _event: Any) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rc = QRectF(self.rect()).adjusted(1.0, 2.0, -1.0, -2.0)
            rad = rc.height() * 0.5

            # Recessed dark glass trough
            painter.setPen(QPen(QColor(95, 225, 255, 130), 1.1))
            painter.setBrush(QColor(3, 14, 28, 215))
            painter.drawRoundedRect(rc, rad, rad)

            if self._ratio > 0.005:
                fill_w = max(rc.height(), rc.width() * self._ratio)
                fill_rc = QRectF(rc.left() + 1.0, rc.top() + 1.0, min(rc.width() - 2.0, fill_w), rc.height() - 2.0)
                fill_rad = fill_rc.height() * 0.5
                fgrad = QLinearGradient(fill_rc.topLeft(), fill_rc.topRight())
                if self._ratio >= 0.88:
                    fgrad.setColorAt(0.0, QColor(255, 120, 80, 235))
                    fgrad.setColorAt(1.0, QColor(255, 65, 65, 245))
                else:
                    fgrad.setColorAt(0.0, QColor(0, 185, 255, 230))
                    fgrad.setColorAt(0.55, QColor(28, 235, 220, 240))
                    fgrad.setColorAt(1.0, QColor(85, 255, 175, 245))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(fgrad))
                painter.drawRoundedRect(fill_rc, fill_rad, fill_rad)

                # Upper cylindrical gloss highlight
                shine_rc = QRectF(fill_rc.left() + 2.0, fill_rc.top() + 1.0, max(2.0, fill_rc.width() - 4.0), fill_rc.height() * 0.45)
                sgrad = QLinearGradient(shine_rc.topLeft(), shine_rc.bottomLeft())
                sgrad.setColorAt(0.0, QColor(255, 255, 255, 165))
                sgrad.setColorAt(1.0, QColor(255, 255, 255, 10))
                painter.setBrush(QBrush(sgrad))
                painter.drawRoundedRect(shine_rc, shine_rc.height() * 0.5, shine_rc.height() * 0.5)

            painter.setPen(QColor(235, 252, 255, 245))
            painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
            painter.drawText(rc, Qt.AlignmentFlag.AlignCenter, self._label_text)
            painter.end()


    class HistoryCardDelegate(QStyledItemDelegate):
        """
        Custom-painted Frutiger Aqua rounded glass screenshot card delegate for `HistoryWindow`.
        Supports both Grid Card mode (`view_mode="grid"`) and Compact List mode (`view_mode="list"`).
        Draws:
          - Layered translucent aqua glass card body with upper specular reflection arc
          - Hover lift + cyan aura and Selected luminous double electric-cyan rim
          - Dark recessed thumbnail well with crisp aspect-ratio-preserving thumbnail
          - Top-right Favorite Star badge (`★`) and top-left OCR indicator pill (`OCR`)
          - Capture title, formatted date, dimensions pill, and file size
        """

        ROLE_ENTRY_META = Qt.ItemDataRole.UserRole + 1
        ROLE_THUMB_PIXMAP = Qt.ItemDataRole.UserRole + 2

        def __init__(self, history_window: "HistoryWindow", parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._win = history_window

        def sizeHint(self, _option: Any, _index: Any) -> QSize:
            if getattr(self._win, "_view_mode", "grid") == "list":
                vp_w = max(360, self._win.grid_list.viewport().width() - 18)
                return QSize(vp_w, 72)
            return QSize(218, 182)

        def paint(self, painter: QPainter, option: Any, index: Any) -> None:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

            raw_rect = QRectF(option.rect)
            row_idx = index.row()
            cid = str(index.data(Qt.ItemDataRole.UserRole) or "")
            meta: Optional[HistoryEntry] = index.data(self.ROLE_ENTRY_META)
            if meta is None and cid:
                meta = self._win.get_cached_entry_meta(cid)

            # Never perform disk I/O or image decoding inside paint():
            # read only in-memory cached QPixmap or schedule asynchronous background decode.
            thumb_pm: Optional[QPixmap] = index.data(self.ROLE_THUMB_PIXMAP)
            if (thumb_pm is None or thumb_pm.isNull()) and cid:
                thumb_pm = self._win.get_cached_thumbnail_pixmap(cid)
                if thumb_pm is None or thumb_pm.isNull():
                    self._win.request_thumbnail_async(cid, item_row=row_idx, high_priority=True)

            is_selected = bool(option.state & QStyle.StateFlag.State_Selected) or (
                self._win.grid_list.currentRow() == row_idx
            )
            is_hovered = (getattr(self._win.grid_list, "_hovered_row", -1) == row_idx) or bool(
                option.state & QStyle.StateFlag.State_MouseOver
            )

            th_spec = get_history_aqua_theme_spec(getattr(self._win, "_aqua_theme", "ocean_current"))
            b_r, b_g, b_b = th_spec["border_rgb"]
            bi_r, bi_g, bi_b = th_spec["border_inner_rgb"]
            cb_r, cb_g, cb_b = th_spec["card_bg_rgb"]
            cs_r, cs_g, cs_b = th_spec["card_sel_rgb"]

            lift_y = -1.6 if (is_hovered and not is_selected) else 0.0
            card_rc = raw_rect.adjusted(5.0, 5.0 + lift_y, -5.0, -5.0 + lift_y)
            card_rad = 13.0

            # 1. Soft outer hover/selection aura glow
            if is_selected or is_hovered:
                glow_rc = card_rc.adjusted(-2.2, -2.0, 2.2, 2.4)
                glow_col = QColor(bi_r, bi_g, bi_b, 88 if is_selected else 48)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(glow_col)
                painter.drawRoundedRect(glow_rc, card_rad + 2.0, card_rad + 2.0)

            # 2. Translucent Frutiger Aqua glass card body
            body_grad = QLinearGradient(card_rc.topLeft(), card_rc.bottomLeft())
            if is_selected:
                body_grad.setColorAt(0.0, QColor(cs_r + 18, min(255, cs_g + 35), min(255, cs_b + 45), 228))
                body_grad.setColorAt(0.55, QColor(cs_r, cs_g, cs_b, 218))
                body_grad.setColorAt(1.0, QColor(cb_r, cb_g + 16, cb_b + 28, 232))
            elif is_hovered:
                body_grad.setColorAt(0.0, QColor(cb_r + 16, cb_g + 34, cb_b + 54, 214))
                body_grad.setColorAt(1.0, QColor(cb_r + 4, cb_g + 12, cb_b + 24, 224))
            else:
                body_grad.setColorAt(0.0, QColor(cb_r + 8, cb_g + 20, cb_b + 36, 198))
                body_grad.setColorAt(1.0, QColor(cb_r, cb_g, cb_b, 214))

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(body_grad))
            painter.drawRoundedRect(card_rc, card_rad, card_rad)

            # 3. Upper curved glass specular sheen
            shine_h = min(28.0, card_rc.height() * 0.28)
            shine_rc = QRectF(card_rc.left() + 2.0, card_rc.top() + 1.5, max(4.0, card_rc.width() - 4.0), shine_h)
            sgrad = QLinearGradient(shine_rc.topLeft(), shine_rc.bottomLeft())
            sgrad.setColorAt(0.0, QColor(255, 255, 255, 78 if is_selected else (58 if is_hovered else 38)))
            sgrad.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setBrush(QBrush(sgrad))
            painter.drawRoundedRect(shine_rc, card_rad - 2.0, card_rad - 2.0)

            view_mode = getattr(self._win, "_view_mode", "grid")
            title_str = meta.display_title if meta is not None else (index.data(Qt.ItemDataRole.DisplayRole) or "Capture")
            is_fav = bool(meta.favorite) if meta is not None else False
            has_ocr = bool(meta.ocr_available) if meta is not None else False
            w_px = int(meta.width) if meta is not None else 0
            h_px = int(meta.height) if meta is not None else 0
            kb = (meta.file_size_bytes / 1024.0) if meta is not None else 0.0
            date_short = (meta.date_iso[:16] if meta and meta.date_iso else "")

            if view_mode == "list":
                # Compact List Card Layout
                well_rc = QRectF(card_rc.left() + 8.0, card_rc.top() + 7.0, 96.0, card_rc.height() - 14.0)
                self._draw_thumbnail_well(painter, well_rc, thumb_pm, is_fav=False, has_ocr=has_ocr)

                tx_left = well_rc.right() + 12.0
                tx_w = max(80.0, card_rc.right() - tx_left - 84.0)
                f_title = QFont("Segoe UI", 10, QFont.Weight.Bold)
                painter.setFont(f_title)
                painter.setPen(QColor(244, 252, 255, 252))
                fm_t = QFontMetrics(f_title)
                elided_t = fm_t.elidedText(("★ " if is_fav else "") + title_str, Qt.TextElideMode.ElideRight if hasattr(Qt, "TextElideMode") else Qt.AlignmentFlag.AlignLeft, int(tx_w)) if hasattr(fm_t, "elidedText") else title_str[:42]
                painter.drawText(
                    QRectF(tx_left, card_rc.top() + 8.0, tx_w, 22.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    elided_t,
                )

                sub_str = f"{date_short}  •  {w_px}×{h_px} px  •  {kb:.1f} KB"
                if meta and meta.ocr_text:
                    snippet = " ".join(meta.ocr_text.splitlines())[:48]
                    sub_str += f"  •  “{snippet}”"
                painter.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
                painter.setPen(QColor(156, 232, 255, 230))
                painter.drawText(
                    QRectF(tx_left, card_rc.top() + 32.0, tx_w + 70.0, 20.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    sub_str,
                )
            else:
                # Grid Card Layout
                well_rc = QRectF(
                    card_rc.left() + 8.0,
                    card_rc.top() + 8.0,
                    card_rc.width() - 16.0,
                    card_rc.height() - 56.0,
                )
                self._draw_thumbnail_well(painter, well_rc, thumb_pm, is_fav=is_fav, has_ocr=has_ocr)

                # Title & Secondary Metadata Footer
                foot_top = well_rc.bottom() + 5.0
                foot_w = card_rc.width() - 16.0
                painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
                painter.setPen(QColor(244, 252, 255, 252))
                short_title = title_str if len(title_str) <= 24 else (title_str[:22] + "…")
                painter.drawText(
                    QRectF(card_rc.left() + 8.0, foot_top, foot_w, 19.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    short_title,
                )

                date_day = date_short.split(" ")[0] if date_short else ""
                sub_line = f"{date_day} • {w_px}×{h_px}"
                painter.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
                painter.setPen(QColor(156, 232, 255, 225))
                painter.drawText(
                    QRectF(card_rc.left() + 8.0, foot_top + 19.0, foot_w, 17.0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    sub_line,
                )

            # 4. Card glass border rim
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if is_selected:
                painter.setPen(QPen(QColor(230, 255, 255, 248), 2.1))
                painter.drawRoundedRect(card_rc, card_rad, card_rad)
                painter.setPen(QPen(QColor(bi_r, bi_g, bi_b, 210), 1.0))
                painter.drawRoundedRect(card_rc.adjusted(1.8, 1.8, -1.8, -1.8), card_rad - 1.5, card_rad - 1.5)
            elif is_hovered:
                painter.setPen(QPen(QColor(175, 248, 255, 225), 1.5))
                painter.drawRoundedRect(card_rc, card_rad, card_rad)
            else:
                painter.setPen(QPen(QColor(b_r, b_g, b_b, 128), 1.1))
                painter.drawRoundedRect(card_rc, card_rad, card_rad)

            painter.restore()

        def _draw_thumbnail_well(
            self,
            painter: QPainter,
            well_rc: QRectF,
            thumb_pm: Optional[QPixmap],
            *,
            is_fav: bool,
            has_ocr: bool,
        ) -> None:
            well_rad = 8.0
            painter.setPen(QPen(QColor(80, 215, 255, 95), 1.0))
            painter.setBrush(QColor(3, 14, 28, 235))
            painter.drawRoundedRect(well_rc, well_rad, well_rad)

            if thumb_pm is not None and not thumb_pm.isNull():
                avail_w = max(8.0, well_rc.width() - 8.0)
                avail_h = max(8.0, well_rc.height() - 8.0)
                pw = max(1.0, float(thumb_pm.width()))
                ph = max(1.0, float(thumb_pm.height()))
                scale = min(avail_w / pw, avail_h / ph)
                dw = pw * scale
                dh = ph * scale
                dx = well_rc.left() + (well_rc.width() - dw) * 0.5
                dy = well_rc.top() + (well_rc.height() - dh) * 0.5
                dst_rc = QRectF(dx, dy, dw, dh)
                painter.drawPixmap(dst_rc.toRect(), thumb_pm)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(255, 255, 255, 55), 0.9))
                painter.drawRect(dst_rc)
            else:
                painter.setPen(QColor(120, 205, 235, 165))
                painter.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
                painter.drawText(well_rc, Qt.AlignmentFlag.AlignCenter, "Preview")

            if has_ocr:
                ocr_rc = QRectF(well_rc.left() + 5.0, well_rc.top() + 5.0, 32.0, 16.0)
                painter.setPen(QPen(QColor(150, 248, 255, 195), 0.9))
                painter.setBrush(QColor(4, 38, 72, 215))
                painter.drawRoundedRect(ocr_rc, 5.0, 5.0)
                painter.setPen(QColor(195, 252, 255, 248))
                painter.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
                painter.drawText(ocr_rc, Qt.AlignmentFlag.AlignCenter, "OCR")

            if is_fav:
                star_rc = QRectF(well_rc.right() - 25.0, well_rc.top() + 5.0, 20.0, 20.0)
                painter.setPen(QPen(QColor(255, 235, 130, 225), 1.0))
                painter.setBrush(QColor(28, 22, 8, 215))
                painter.drawEllipse(star_rc)
                painter.setPen(QColor(255, 215, 55, 255))
                painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
                painter.drawText(star_rc, Qt.AlignmentFlag.AlignCenter, "★")


    class HistoryGalleryListWidget(QListWidget):
        """Screenshot gallery list widget with hover-row tracking for smooth Aqua card highlights."""

        def __init__(self, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._hovered_row: int = -1
            self.setMouseTracking(True)
            self.viewport().setMouseTracking(True)

        def mouseMoveEvent(self, event: Any) -> None:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            new_row = idx.row() if (idx is not None and idx.isValid()) else -1
            if new_row != self._hovered_row:
                self._hovered_row = new_row
                self.viewport().update()
            super().mouseMoveEvent(event)

        def leaveEvent(self, event: Any) -> None:
            if self._hovered_row != -1:
                self._hovered_row = -1
                self.viewport().update()
            super().leaveEvent(event)


    class _BatchExportSignalRelay(QObject):
        """Marshals background batch re-export progress and completion onto the Qt GUI thread."""
        progress_updated = pyqtSignal(int, int, object)
        batch_finished = pyqtSignal(object)


    class HistoryBatchReExportDialog(QDialog):
        """
        Real Frutiger Aqua Qt Batch Re-Export Workflow Dialog (`QDialog`):
          - Inspects selected History captures and clearly displays how many have retained `.exr`
            HDR originals versus SDR-only / missing-source captures.
          - Lets the user choose destination folder, built-in OR user-created tone-mapping preset
            (from `HdrPresetStore`), output format (`sdr_png`, `sdr_jpg`, `hdr_exr`, `dual_png_exr`,
            `hdr_jxr`, `dual_png_jxr`), naming pattern, annotation inclusion, ordinary SDR copy
            fallback toggle, and collision behavior (`rename`, `skip`, `overwrite` with explicit
            confirmation defaulting to Cancel).
          - Runs expensive source decoding, tone mapping, encoding, and verification off the Qt GUI
            thread (`PrismwakeBatchReExportWorker`) with bounded single-item memory, live progress bar,
            and a functional `Cancel Job` button wired to `threading.Event`.
        """

        def __init__(
            self,
            history_window: "HistoryWindow",
            selected_entries: Sequence[HistoryEntry],
            *,
            preset_store: Optional[Any] = None,
            default_dest_dir: Optional[Path | str] = None,
            parent: Optional[QWidget] = None,
        ) -> None:
            super().__init__(parent or history_window)
            from hdrstudio.jxr_wic import is_jxr_codec_available
            from hdrstudio.presets import HdrPresetStore

            self._history_window = history_window
            self.store = history_window.store
            self.selected_entries: List[HistoryEntry] = list(selected_entries)
            self.selected_capture_ids: List[str] = [e.capture_id for e in self.selected_entries]
            self.hdr_capable_count: int = sum(1 for e in self.selected_entries if e.hdr_source_exists)
            self.sdr_only_count: int = len(self.selected_entries) - self.hdr_capable_count

            if preset_store is not None:
                self._preset_store = preset_store
            else:
                try:
                    self._preset_store = HdrPresetStore(self.store.root_dir / "hdr_studio_presets.json")
                except Exception:
                    self._preset_store = HdrPresetStore()

            self._gui_thread_id: int = threading.get_ident()
            self.last_worker_thread_id: Optional[int] = None
            self._worker_thread: Optional[threading.Thread] = None
            self._cancel_event = threading.Event()
            self._running: bool = False
            self._worker_item_delay_sec: float = 0.0
            self.last_summary: Optional[BatchReExportSummary] = None
            self.progress_events: List[Tuple[int, int, str]] = []

            self._relay = _BatchExportSignalRelay(self)
            _qconn = getattr(getattr(Qt, "ConnectionType", None), "QueuedConnection", None)
            if _qconn is not None:
                try:
                    self._relay.progress_updated.connect(self._on_worker_progress_gui, _qconn)
                    self._relay.batch_finished.connect(self._on_worker_finished_gui, _qconn)
                except TypeError:
                    self._relay.progress_updated.connect(self._on_worker_progress_gui)
                    self._relay.batch_finished.connect(self._on_worker_finished_gui)
            else:
                self._relay.progress_updated.connect(self._on_worker_progress_gui)
                self._relay.batch_finished.connect(self._on_worker_finished_gui)

            self.setWindowTitle("Prismwake — Batch Re-Export Selected Captures")
            self.resize(660, 560)
            self.setMinimumSize(560, 480)

            def_dir = (
                Path(default_dest_dir)
                if default_dest_dir is not None
                else (self.store.root_dir / "batch_exports")
            )

            outer = QVBoxLayout(self)
            outer.setContentsMargins(14, 14, 14, 14)
            outer.setSpacing(10)

            # 1. Selection & HDR Provenance Summary Card
            self.summary_panel = AquaGlassPanel(self, radius=13.0, tint_style="aqua", deep_veil_alpha=76)
            sum_layout = QVBoxLayout(self.summary_panel)
            sum_layout.setContentsMargins(12, 10, 12, 10)
            sum_layout.setSpacing(4)

            self.selection_summary_lbl = QLabel(
                f"<b>Selected Captures: {len(self.selected_entries)}</b>  •  "
                f"<span style='color:#9EFFD8;'>Retained HDR (.exr) Originals: {self.hdr_capable_count}</span>  •  "
                f"<span style='color:#FFE29A;'>SDR-Only / Missing HDR Original: {self.sdr_only_count}</span>"
            )
            self.selection_summary_lbl.setWordWrap(True)
            sum_layout.addWidget(self.selection_summary_lbl)

            self.sdr_warning_lbl = QLabel(
                "Captures with retained HDR (.exr) sources are genuinely re-tone-mapped in 32-bit linear scRGB. "
                "SDR-only or cleaned captures are never fake-tone-mapped as HDR and will be skipped unless "
                "ordinary 8-bit SDR copy fallback is explicitly enabled below for PNG/JPEG."
            )
            self.sdr_warning_lbl.setWordWrap(True)
            self.sdr_warning_lbl.setStyleSheet("font-size: 11px; color: #CDEFFF; background: transparent;")
            sum_layout.addWidget(self.sdr_warning_lbl)
            outer.addWidget(self.summary_panel)

            # 2. Options Card
            self.options_panel = AquaGlassPanel(self, radius=13.0, tint_style="dialog", deep_veil_alpha=92)
            opt_layout = QVBoxLayout(self.options_panel)
            opt_layout.setContentsMargins(12, 10, 12, 10)
            opt_layout.setSpacing(8)

            # Destination row
            dest_row = QHBoxLayout()
            dest_row.addWidget(QLabel("Destination Folder:"))
            self.dest_edit = QLineEdit(str(def_dir), self.options_panel)
            dest_row.addWidget(self.dest_edit, 1)
            self.browse_dest_btn = create_aqua_gel_button(
                "Browse...",
                variant="glass",
                parent=self.options_panel,
                tooltip="Choose destination directory for batch re-export",
                min_height=29,
            )
            self.browse_dest_btn.clicked.connect(self._browse_destination)
            dest_row.addWidget(self.browse_dest_btn)
            opt_layout.addLayout(dest_row)

            # Preset row (Built-in + User-created presets from HdrPresetStore)
            preset_row = QHBoxLayout()
            preset_row.addWidget(QLabel("Tone-Mapping Preset:"))
            self.preset_combo = QComboBox(self.options_panel)
            self.refresh_presets()
            preset_row.addWidget(self.preset_combo, 1)
            opt_layout.addLayout(preset_row)

            # Output Format row
            fmt_row = QHBoxLayout()
            fmt_row.addWidget(QLabel("Output Format:"))
            self.format_combo = QComboBox(self.options_panel)
            self.format_combo.addItem("SDR PNG (.png) — 8-bit sRGB Tone-Mapped", "sdr_png")
            self.format_combo.addItem("SDR JPEG (.jpg) — 8-bit sRGB Tone-Mapped", "sdr_jpg")
            self.format_combo.addItem("HDR OpenEXR (.exr) — 16-bit Float Linear scRGB", "hdr_exr")
            self.format_combo.addItem("Dual SDR PNG + HDR OpenEXR (.png + .exr)", "dual_png_exr")
            self.format_combo.addItem("Windows HDR JPEG XR (.jxr)", "hdr_jxr")
            self.format_combo.addItem("Dual SDR PNG + Windows HDR JPEG XR (.png + .jxr)", "dual_png_jxr")
            if not is_jxr_codec_available():
                model = self.format_combo.model() if hasattr(self.format_combo, 'model') else None
                if model is not None:
                    for idx_j in (4, 5):
                        it_m = model.item(idx_j)
                        if it_m is not None:
                            it_m.setEnabled(False)
            fmt_row.addWidget(self.format_combo, 1)
            opt_layout.addLayout(fmt_row)

            # Naming pattern & Collision policy row
            name_row = QHBoxLayout()
            name_row.addWidget(QLabel("Naming Pattern:"))
            self.naming_edit = QLineEdit("{title}_{preset}", self.options_panel)
            self.naming_edit.setToolTip("Supported tokens: {title}, {capture_id}, {preset}, {date}, {index}")
            name_row.addWidget(self.naming_edit, 1)

            name_row.addSpacing(8)
            name_row.addWidget(QLabel("Collision Policy:"))
            self.conflict_combo = QComboBox(self.options_panel)
            self.conflict_combo.addItem("Auto-Rename (Keep Existing)", "rename")
            self.conflict_combo.addItem("Skip Existing Files", "skip")
            self.conflict_combo.addItem("Overwrite Existing (Confirm First)", "overwrite")
            name_row.addWidget(self.conflict_combo)
            opt_layout.addLayout(name_row)

            # Checkboxes for Annotations and SDR-only copy fallback
            self.include_annotations_chk = QCheckBox(
                "Include editable capture annotations on re-exported images",
                self.options_panel,
            )
            self.include_annotations_chk.setChecked(True)
            opt_layout.addWidget(self.include_annotations_chk)

            self.allow_sdr_fallback_chk = QCheckBox(
                "For SDR-only captures: copy/convert ordinary 8-bit SDR image (PNG/JPEG only; never fake HDR)",
                self.options_panel,
            )
            self.allow_sdr_fallback_chk.setChecked(False)
            opt_layout.addWidget(self.allow_sdr_fallback_chk)
            outer.addWidget(self.options_panel)

            # 3. Progress Bar & Per-Item Results Log
            self.progress_panel = AquaGlassPanel(self, radius=13.0, tint_style="well", deep_veil_alpha=0)
            prog_layout = QVBoxLayout(self.progress_panel)
            prog_layout.setContentsMargins(12, 10, 12, 10)
            prog_layout.setSpacing(6)

            self.status_lbl = QLabel("Ready to start batch re-export.")
            self.status_lbl.setStyleSheet("font-size: 11px; color: #B8F6FF; background: transparent;")
            prog_layout.addWidget(self.status_lbl)

            self.progress_bar = QProgressBar(self.progress_panel)
            self.progress_bar.setRange(0, max(1, len(self.selected_entries)))
            self.progress_bar.setValue(0)
            prog_layout.addWidget(self.progress_bar)

            self.results_text = QPlainTextEdit(self.progress_panel)
            self.results_text.setReadOnly(True)
            self.results_text.setPlaceholderText("Per-item batch re-export progress and summary will appear here...")
            self.results_text.setMinimumHeight(110)
            prog_layout.addWidget(self.results_text, 1)
            outer.addWidget(self.progress_panel, 1)

            # 4. Action Buttons Row
            btn_row = QHBoxLayout()
            btn_row.setSpacing(8)
            self.start_btn = create_aqua_gel_button(
                "✦ Start Batch Re-Export",
                variant="emerald",
                parent=self,
                tooltip="Run batch re-export asynchronously off the GUI thread",
                min_height=34,
            )
            self.start_btn.clicked.connect(lambda _c=False: self.start_batch_export())
            btn_row.addWidget(self.start_btn)

            self.cancel_job_btn = create_aqua_gel_button(
                "Cancel Job",
                variant="ruby",
                parent=self,
                tooltip="Cancel the in-progress batch re-export safely without leaving orphan .tmp files",
                min_height=34,
            )
            self.cancel_job_btn.setEnabled(False)
            self.cancel_job_btn.clicked.connect(lambda _c=False: self.cancel_active_job())
            btn_row.addWidget(self.cancel_job_btn)

            btn_row.addStretch(1)

            self.close_btn = create_aqua_gel_button(
                "Close",
                variant="glass",
                parent=self,
                tooltip="Close Batch Re-Export dialog",
                min_height=34,
            )
            self.close_btn.clicked.connect(self.close)
            btn_row.addWidget(self.close_btn)
            outer.addLayout(btn_row)

        def refresh_presets(self) -> None:
            self.preset_combo.clear()
            self.preset_combo.addItem("Keep Each Capture's Saved Studio Recipe", "project")
            for pr in self._preset_store.list_all_presets():
                tag = "[Built-in]" if pr.is_builtin else "[User]"
                self.preset_combo.addItem(f"{pr.name} {tag}", pr.preset_id)

        def _browse_destination(self) -> None:
            chosen = QFileDialog.getExistingDirectory(
                self,
                "Choose Batch Re-Export Destination Folder",
                self.dest_edit.text().strip() or str(Path.home()),
            )
            if chosen:
                self.dest_edit.setText(chosen)

        @property
        def is_running(self) -> bool:
            return self._running

        def start_batch_export(self, *, confirm_overwrite: Optional[bool] = None) -> bool:
            if self._running or not self.selected_capture_ids:
                return False

            dest_str = self.dest_edit.text().strip()
            if not dest_str:
                return False
            dest_dir = Path(dest_str).expanduser()
            preset_id = str(self.preset_combo.currentData() or "project")
            export_fmt = str(self.format_combo.currentData() or "sdr_png")
            naming_pat = self.naming_edit.text().strip() or "{title}_{preset}"
            conflict_pol = str(self.conflict_combo.currentData() or "rename")
            inc_ann = bool(self.include_annotations_chk.isChecked())
            allow_sdr_fb = bool(self.allow_sdr_fallback_chk.isChecked())

            # Enforce explicit overwrite confirmation defaulting to Cancel before overwriting any existing file
            if conflict_pol == "overwrite":
                colliding = self.store.inspect_batch_reexport_conflicts(
                    self.selected_capture_ids,
                    dest_dir,
                    preset_or_params=preset_id,
                    export_format=export_fmt,
                    naming_pattern=naming_pat,
                    allow_ordinary_sdr_copy_fallback=allow_sdr_fb,
                    preset_store=self._preset_store,
                )
                if colliding:
                    if confirm_overwrite is False:
                        self.status_lbl.setText("Batch re-export cancelled (existing files were not overwritten).")
                        return False
                    if confirm_overwrite is None:
                        preview_names = "\n".join(f"• {p.name}" for p in colliding[:6])
                        if len(colliding) > 6:
                            preview_names += f"\n…and {len(colliding) - 6} more file(s)"
                        msg_box = QMessageBox(self)
                        msg_box.setIcon(QMessageBox.Icon.Warning)
                        msg_box.setWindowTitle("Confirm Batch File Overwrite")
                        msg_box.setText(
                            f"Batch re-export will overwrite {len(colliding)} existing file(s) in:\n"
                            f"{dest_dir}\n\n{preview_names}\n\n"
                            "Do you want to overwrite these files?"
                        )
                        cancel_b = msg_box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
                        overwrite_b = msg_box.addButton("Overwrite Existing Files", QMessageBox.ButtonRole.AcceptRole)
                        msg_box.setDefaultButton(cancel_b)
                        msg_box.setEscapeButton(cancel_b)
                        msg_box.exec()
                        if msg_box.clickedButton() is not overwrite_b:
                            self.status_lbl.setText("Batch re-export cancelled (existing files preserved).")
                            return False

            self._cancel_event.clear()
            self._running = True
            self.last_summary = None
            self.progress_events.clear()
            self.results_text.clear()
            self.progress_bar.setRange(0, max(1, len(self.selected_capture_ids)))
            self.progress_bar.setValue(0)
            self.status_lbl.setText(f"Exporting 0 / {len(self.selected_capture_ids)}...")
            self.start_btn.setEnabled(False)
            self.cancel_job_btn.setEnabled(True)

            cids_snapshot = list(self.selected_capture_ids)
            delay_s = float(self._worker_item_delay_sec)

            def _bg_worker() -> None:
                self.last_worker_thread_id = threading.get_ident()
                summary = self.store.batch_reexport_captures(
                    cids_snapshot,
                    dest_dir,
                    preset_or_params=preset_id,
                    export_format=export_fmt,
                    naming_pattern=naming_pat,
                    conflict_policy=conflict_pol,
                    include_annotations=inc_ann,
                    allow_ordinary_sdr_copy_fallback=allow_sdr_fb,
                    record_variants_in_history=True,
                    preset_store=self._preset_store,
                    per_item_delay_sec=delay_s,
                    progress_callback=lambda idx, tot, item_res: self._relay.progress_updated.emit(idx, tot, item_res),
                    cancel_event=self._cancel_event,
                )
                self._relay.batch_finished.emit(summary)

            self._worker_thread = threading.Thread(
                target=_bg_worker,
                name="PrismwakeBatchReExportWorker",
                daemon=True,
            )
            self._worker_thread.start()
            return True

        def cancel_active_job(self) -> None:
            self._cancel_event.set()
            if self._running:
                self.status_lbl.setText("Cancelling batch re-export after current operation...")

        def _on_worker_progress_gui(self, idx: int, total: int, item_res: BatchReExportItemResult) -> None:
            self.progress_bar.setValue(idx)
            self.status_lbl.setText(f"Processed {idx} / {total}: {item_res.title} ({item_res.status})")
            self.progress_events.append((idx, total, item_res.status))
            if item_res.status == "exported":
                src_tag = "HDR Source (.exr)" if item_res.used_hdr_source else "Ordinary SDR Copy"
                files_str = ", ".join(p.name for p in item_res.output_paths)
                self.results_text.appendPlainText(f"[{idx}/{total}] EXPORTED ({src_tag}): {item_res.title} -> {files_str}")
            elif item_res.status == "skipped_no_hdr_source":
                self.results_text.appendPlainText(f"[{idx}/{total}] SKIPPED (No HDR Source): {item_res.title}")
            elif item_res.status == "skipped_conflict":
                self.results_text.appendPlainText(f"[{idx}/{total}] SKIPPED (Existing File): {item_res.title}")
            elif item_res.status == "cancelled":
                self.results_text.appendPlainText(f"[{idx}/{total}] CANCELLED: {item_res.title}")
            else:
                self.results_text.appendPlainText(f"[{idx}/{total}] FAILED: {item_res.title} ({item_res.error_message})")

        def _on_worker_finished_gui(self, summary: BatchReExportSummary) -> None:
            self.start_btn.setEnabled(True)
            self.cancel_job_btn.setEnabled(False)
            state_word = "Cancelled" if summary.cancelled else "Completed"
            summary_line = (
                f"Batch Re-Export {state_word}: {summary.exported_count} exported, "
                f"{summary.skipped_no_hdr_source_count} skipped (no HDR source), "
                f"{summary.skipped_conflict_count} skipped (conflict), "
                f"{summary.cancelled_count} cancelled, {summary.failed_count} failed."
            )
            self.status_lbl.setText(summary_line)
            self.results_text.appendPlainText(f"\n=== {summary_line} ===")
            try:
                self._history_window.refresh_gallery()
            except Exception:
                pass
            self.last_summary = summary
            self._running = False

        def wait_for_completion(self, timeout: float = 10.0) -> Optional[BatchReExportSummary]:
            deadline = time.perf_counter() + max(0.05, float(timeout))
            while time.perf_counter() < deadline:
                QCoreApplication.processEvents()
                if not self._running and self.last_summary is not None:
                    if self._worker_thread is not None and self._worker_thread.is_alive():
                        self._worker_thread.join(timeout=0.5)
                    QCoreApplication.processEvents()
                    return self.last_summary
                time.sleep(0.005)
            if self._worker_thread is not None and self._worker_thread.is_alive():
                self._worker_thread.join(timeout=0.5)
            QCoreApplication.processEvents()
            return self.last_summary

        def closeEvent(self, event: Any) -> None:
            if self._running:
                self._cancel_event.set()
                if self._worker_thread is not None and self._worker_thread.is_alive():
                    self._worker_thread.join(timeout=0.25)
            super().closeEvent(event)


    class HistoryWindow(QDialog):
        """
        Dedicated Frutiger Aqua Screenshot History Gallery Window:
          - Top Header Bar: Title, live item count badge, instant debounced search bar (`Ctrl+F`),
            sort selector, Grid / Compact List view toggle, `New Capture`, and `Storage & Privacy Settings`.
          - Left Sidebar (`AquaGlassPanel`): Frutiger Aqua category filter pills (`All Captures`,
            `★ Favorites`, `Recent (7 Days)`, `Recognized Text`) with live counts, structured
            Storage & Privacy liquid meter card, and visually separated destructive actions.
          - Center Gallery (`AquaGlassPanel`): Custom-painted rounded Frutiger Aqua glass cards
            (`HistoryCardDelegate`) with lazy/cached thumbnails, hover lift, selection glow,
            and clean empty/no-results states.
          - Right Preview & Inspector Panel (`AquaGlassPanel`): Undistorted aspect-ratio screenshot
            preview well, capture metadata badges, Recognized Text (OCR) card, and logically
            grouped `AeroGelButton` actions.
        """

        reopenInEditorRequested = pyqtSignal(object, str)       # (PIL.Image, title)
        reopenInHdrStudioRequested = pyqtSignal(str)            # (capture_id)
        pinImageRequested = pyqtSignal(object, str)             # (PIL.Image, title)
        pinEntryRequested = pyqtSignal(object, str, str)        # (PIL.Image, title, capture_id)
        openSettingsRequested = pyqtSignal()
        newCaptureRequested = pyqtSignal()
        _previewDecodedSignal = pyqtSignal(int, str)
        _thumbDecodedSignal = pyqtSignal(int)

        INITIAL_VIEWPORT_THUMB_COUNT: int = 16
        THUMB_GUI_DRAIN_BATCH: int = 24
        THUMB_CACHE_CAPACITY: int = 300
        PREVIEW_CACHE_CAPACITY: int = 32

        def __init__(
            self,
            store: ScreenshotHistoryStore,
            *,
            ocr_runner: Optional[Callable[[Image.Image], str]] = None,
            aqua_theme: str = "ocean_current",
            animation_intensity: str = "medium",
            glass_transparency: int = 72,
            safe_mode: bool = False,
            disable_continuous_animations: bool = False,
            preset_store: Optional[Any] = None,
            monitor_manager: Optional[Any] = None,
            parent: Optional[QWidget] = None,
        ) -> None:
            super().__init__(parent)
            self.store = store
            self._ocr_runner = ocr_runner
            self._preset_store = preset_store
            self._monitor_manager = monitor_manager
            self._active_batch_reexport_dialog: Optional[HistoryBatchReExportDialog] = None
            self._cancelled_hdr_cleanup_count: int = 0
            self._current_filter: str = "all"
            self._view_mode: str = "grid"
            self._entries: List[HistoryEntry] = []
            self._last_opened_location: Optional[Path] = None

            self._aqua_theme_display: str = str(aqua_theme or "Bondi Blue")
            self._aqua_theme: str = normalize_history_aqua_theme(aqua_theme)
            self._animation_intensity: str = str(animation_intensity or "medium").strip().lower()
            gt_f = float(glass_transparency)
            self._glass_transparency_float: float = gt_f if gt_f <= 1.0 else (gt_f / 100.0)
            self._glass_transparency: int = max(10, min(95, int(round(gt_f * 100.0)) if gt_f <= 1.0 else int(gt_f)))
            self._safe_mode: bool = bool(safe_mode)
            self._disable_continuous: bool = bool(disable_continuous_animations)
            self.current_entries: List[HistoryEntry] = []
            self.category_counts: Dict[str, int] = {"all": 0, "favorites": 0, "recent": 0, "recent_7d": 0, "with_text": 0, "with_ocr": 0}
            self.empty_state_kind: str = "empty"

            # Bounded LRU QPixmap caches & genuine asynchronous off-thread decode state
            self._gui_thread_id: int = threading.get_ident()
            self._closing: bool = False
            self._async_lock = threading.Lock()
            self._entry_meta_by_id: Dict[str, HistoryEntry] = {}

            self._thumb_pixmap_cache: "OrderedDict[str, QPixmap]" = OrderedDict()
            self._preview_pixmap_cache: "OrderedDict[str, QPixmap]" = OrderedDict()
            self._gallery_load_gen: int = 0
            self._pending_thumb_rows: List[Tuple[int, str, int]] = []
            self._inflight_thumb_cids: set[str] = set()
            self._completed_thumb_decodes: List[Tuple[int, int, str, int, int, Optional[bytes]]] = []
            self._thumb_worker_thread: Optional[threading.Thread] = None
            self._thumb_worker_event = threading.Event()
            self._explicit_visible_range: Optional[Tuple[int, int]] = None

            self._current_preview_full_pixmap: Optional[QPixmap] = None
            self._current_preview_is_thumbnail: bool = False
            self._current_preview_stage: str = "empty"
            self._current_preview_cid: Optional[str] = None
            self._preview_load_gen: int = 0
            self._pending_preview_request: Optional[Tuple[int, str]] = None
            self._preview_worker_busy: bool = False
            self._completed_preview_decodes: List[Tuple[int, str, int, int, Optional[bytes]]] = []
            self._preview_worker_thread: Optional[threading.Thread] = None
            self._preview_worker_event = threading.Event()
            self._preview_decode_delay_sec: float = 0.0

            # Verification & telemetry counters
            self._paint_sync_decode_count: int = 0
            self._bg_thumb_decode_count: int = 0
            self._last_thumb_decode_thread_id: Optional[int] = None
            self._last_thumb_pixmap_thread_id: Optional[int] = None
            self._thumb_decode_order: List[str] = []
            self._bg_preview_decode_count: int = 0
            self._cancelled_preview_decode_count: int = 0
            self._ignored_stale_preview_count: int = 0
            self._last_preview_decode_thread_id: Optional[int] = None
            self._last_preview_gui_update_thread_id: Optional[int] = None

            # Window background optical water & glass cache
            self._cached_base_pix: Optional[QPixmap] = None
            self._cached_water_frame: Optional[QPixmap] = None
            self._cached_dlg_scale: float = -1.0
            self._cached_theme_key: str = ""
            self._cached_trans_val: int = -1
            self._water_dirty: bool = True
            self._wave_paths = (
                QPainterPath(),
                QPainterPath(),
                QPainterPath(),
                QPainterPath(),
            )
            tk = _resolve_prismwake_toolkit()
            opt_cls = tk.get("AquaOpticalFieldRenderer")
            self._optical_renderer = (
                opt_cls(grid_w=176, grid_h=56, aspect=2.4) if opt_cls is not None else None
            )

            self.setWindowTitle("Prismwake — Screenshot History Gallery")
            self.setWindowFlags(
                Qt.WindowType.Window
                | Qt.WindowType.WindowTitleHint
                | Qt.WindowType.WindowSystemMenuHint
                | Qt.WindowType.WindowMinMaxButtonsHint
                | Qt.WindowType.WindowCloseButtonHint
            )
            self.resize(1180, 740)
            self.setMinimumSize(860, 520)

            self._search_timer = QTimer(self)
            self._search_timer.setSingleShot(True)
            self._search_timer.setInterval(150)
            self._search_timer.timeout.connect(self.refresh_gallery)

            self._thumb_batch_timer = QTimer(self)
            self._thumb_batch_timer.setInterval(10)
            self._thumb_batch_timer.timeout.connect(self._drain_async_decodes_on_gui_thread)
            self._previewDecodedSignal.connect(self._on_preview_decoded_signal)
            self._thumbDecodedSignal.connect(self._on_thumb_decoded_signal)

            self._build_ui()
            self.apply_aqua_theme_and_config(
                aqua_theme=self._aqua_theme_display,
                animation_intensity=self._animation_intensity,
                glass_transparency=self._glass_transparency_float,
                safe_mode=self._safe_mode,
                disable_continuous_animations=self._disable_continuous,
            )
            self.reconcile_pending_exports_on_open()
            self.refresh_gallery()

        @property
        def selected_capture_id(self) -> Optional[str]:
            entry = self._current_entry()
            return entry.capture_id if entry is not None else None

        @selected_capture_id.setter
        def selected_capture_id(self, cid: Optional[str]) -> None:
            if not cid:
                return
            target = str(cid)
            for i in range(self.grid_list.count()):
                it = self.grid_list.item(i)
                if it is not None and str(it.data(Qt.ItemDataRole.UserRole) or "") == target:
                    self.grid_list.blockSignals(True)
                    try:
                        if hasattr(self.grid_list, "clearSelection"):
                            self.grid_list.clearSelection()
                        else:
                            for r_idx in range(self.grid_list.count()):
                                r_it = self.grid_list.item(r_idx)
                                if r_it is not None:
                                    r_it.setSelected(False)
                        self.grid_list.setCurrentRow(i)
                        it.setSelected(True)
                    finally:
                        self.grid_list.blockSignals(False)
                    self._on_selection_changed()
                    return

        def _build_ui(self) -> None:
            self._apply_stylesheet()

            outer_layout = QVBoxLayout(self)
            outer_layout.setContentsMargins(14, 12, 14, 14)
            outer_layout.setSpacing(10)

            # -----------------------------------------------------------------
            # 1. Top Header Bar (`self.header_panel`)
            # -----------------------------------------------------------------
            self.header_panel = AquaGlassPanel(self, radius=16.0, tint_style="aqua", deep_veil_alpha=72)
            self.header_panel.setMinimumHeight(54)
            hdr_layout = QHBoxLayout(self.header_panel)
            hdr_layout.setContentsMargins(16, 8, 16, 8)
            hdr_layout.setSpacing(10)

            self.header_title_lbl = QLabel("<b>✦ Prismwake History</b>")
            self.header_title_lbl.setStyleSheet("font-size: 16px; color: #EFFFFF; background: transparent;")
            hdr_layout.addWidget(self.header_title_lbl)

            self.header_count_badge = QLabel("0 captures")
            self.header_count_badge.setStyleSheet(
                "font-size: 11px; font-weight: 600; color: #9CF6FF; "
                "background: rgba(4, 34, 68, 175); border: 1px solid rgba(110, 235, 255, 130); "
                "border-radius: 10px; padding: 3px 10px;"
            )
            hdr_layout.addWidget(self.header_count_badge)

            hdr_layout.addSpacing(6)

            self.search_edit = QLineEdit(self.header_panel)
            self.search_edit.setPlaceholderText(
                "Search captures by title, date, filename, or recognized OCR text... (Ctrl+F)"
            )
            self.search_edit.setMinimumWidth(260)
            self.search_edit.textChanged.connect(self._on_search_text_edited)
            hdr_layout.addWidget(self.search_edit, 1)

            self.clear_search_btn = create_aqua_gel_button(
                "✕",
                variant="glass",
                parent=self.header_panel,
                tooltip="Clear search query",
                min_height=30,
            )
            self.clear_search_btn.setFixedWidth(36)
            self.clear_search_btn.setVisible(False)
            self.clear_search_btn.clicked.connect(lambda _c=False: self.set_search_query(""))
            hdr_layout.addWidget(self.clear_search_btn)

            sort_lbl = QLabel("Sort:")
            sort_lbl.setStyleSheet("font-weight: 600; color: #C8F6FF; background: transparent;")
            hdr_layout.addWidget(sort_lbl)

            self.sort_combo = QComboBox(self.header_panel)
            self.sort_combo.addItem("Newest First", "newest")
            self.sort_combo.addItem("Oldest First", "oldest")
            self.sort_combo.addItem("Largest File", "largest")
            self.sort_combo.addItem("Smallest File", "smallest")
            self.sort_combo.addItem("Favorites First", "favorites_first")
            self.sort_combo.currentIndexChanged.connect(lambda _i: self.refresh_gallery())
            hdr_layout.addWidget(self.sort_combo)

            self.view_grid_btn = create_aqua_gel_button(
                "⊞ Grid",
                variant="glass",
                parent=self.header_panel,
                checkable=True,
                tooltip="Grid Card View",
                min_height=30,
            )
            self.view_grid_btn.setChecked(True)
            self.view_grid_btn.clicked.connect(lambda _c=False: self.set_view_mode("grid"))
            hdr_layout.addWidget(self.view_grid_btn)

            self.view_list_btn = create_aqua_gel_button(
                "☰ List",
                variant="glass",
                parent=self.header_panel,
                checkable=True,
                tooltip="Compact List View",
                min_height=30,
            )
            self.view_list_btn.clicked.connect(lambda _c=False: self.set_view_mode("list"))
            hdr_layout.addWidget(self.view_list_btn)

            self.new_capture_btn = create_aqua_gel_button(
                "✦ New Capture",
                variant="emerald",
                parent=self.header_panel,
                tooltip="Start a new screenshot capture",
                min_height=32,
            )
            self.new_capture_btn.clicked.connect(self.newCaptureRequested.emit)
            hdr_layout.addWidget(self.new_capture_btn)

            self.settings_btn = create_aqua_gel_button(
                "Storage & Privacy Settings",
                variant="glass",
                parent=self.header_panel,
                tooltip="Open Prismwake Settings directly to Screenshot History & Storage Privacy",
                min_height=32,
            )
            self.settings_btn.clicked.connect(self.openSettingsRequested.emit)
            hdr_layout.addWidget(self.settings_btn)

            outer_layout.addWidget(self.header_panel)

            # -----------------------------------------------------------------
            # 2. Main 3-Region Body Layout
            # -----------------------------------------------------------------
            body_layout = QHBoxLayout()
            body_layout.setContentsMargins(0, 0, 0, 0)
            body_layout.setSpacing(10)

            # 2A. Left Filter & Storage Sidebar (`self.sidebar_panel`)
            self.sidebar_panel = AquaGlassPanel(self, radius=16.0, tint_style="dialog", deep_veil_alpha=96)
            self.sidebar_panel.setFixedWidth(234)
            side_layout = QVBoxLayout(self.sidebar_panel)
            side_layout.setContentsMargins(12, 12, 12, 12)
            side_layout.setSpacing(7)

            cat_hdr = QLabel("<b>LIBRARY VIEWS</b>")
            cat_hdr.setStyleSheet("font-size: 11px; letter-spacing: 1px; color: #8CEEFF; background: transparent;")
            side_layout.addWidget(cat_hdr)

            self.category_specs = [
                ("All Captures", "all"),
                ("★ Favorites", "favorites"),
                ("Recent (7 Days)", "recent"),
                ("With Recognized Text", "with_text"),
            ]
            self.category_buttons: Dict[str, QPushButton] = {}
            self.nav_list = QListWidget(self.sidebar_panel)
            for label, code in self.category_specs:
                it = QListWidgetItem(label)
                it.setData(Qt.ItemDataRole.UserRole, code)
                self.nav_list.addItem(it)

                pill_btn = create_aqua_gel_button(
                    label,
                    variant="glass",
                    parent=self.sidebar_panel,
                    checkable=True,
                    tooltip=f"Filter gallery: {label}",
                    min_height=34,
                )
                pill_btn.setChecked(code == "all")
                pill_btn.clicked.connect(lambda _c=False, m=code: self.set_filter_mode(m))
                side_layout.addWidget(pill_btn)
                self.category_buttons[code] = pill_btn

            self.nav_list.setCurrentRow(0)
            self.nav_list.currentRowChanged.connect(self._on_nav_changed)
            self.nav_list.setVisible(False)

            side_layout.addSpacing(4)

            # Structured Storage & Privacy Meter Card
            self.storage_card = AquaGlassPanel(self.sidebar_panel, radius=13.0, tint_style="well", deep_veil_alpha=0)
            st_layout = QVBoxLayout(self.storage_card)
            st_layout.setContentsMargins(10, 9, 10, 9)
            st_layout.setSpacing(5)

            st_hdr_row = QHBoxLayout()
            st_title = QLabel("<b>STORAGE & PRIVACY</b>")
            st_title.setStyleSheet("font-size: 10px; color: #8CEEFF; background: transparent;")
            st_hdr_row.addWidget(st_title)
            self.privacy_badge_lbl = QLabel("Saved/Copied")
            self.privacy_badge_lbl.setStyleSheet(
                "font-size: 10px; font-weight: 700; color: #B8FFF0; "
                "background: rgba(0, 140, 160, 110); border-radius: 6px; padding: 1px 6px;"
            )
            st_hdr_row.addWidget(self.privacy_badge_lbl)
            st_layout.addLayout(st_hdr_row)

            self.storage_meter_bar = AquaStorageMeterBar(self.storage_card)
            st_layout.addWidget(self.storage_meter_bar)

            self.storage_label = QLabel("")
            self.storage_label.setWordWrap(True)
            self.storage_label.setStyleSheet("font-size: 11px; color: #C8F2FF; background: transparent;")
            st_layout.addWidget(self.storage_label)

            self.recovery_status_label = QLabel("No pending export receipts")
            self.recovery_status_label.setWordWrap(True)
            self.recovery_status_label.setStyleSheet(
                "font-size: 10px; font-weight: 600; color: #A6FFE8; "
                "background: rgba(0, 72, 96, 130); border-radius: 6px; padding: 3px 6px;"
            )
            self.recovery_status_label.setVisible(False)
            st_layout.addWidget(self.recovery_status_label)

            self.btn_retry_pending_exports = create_aqua_gel_button(
                "Retry Pending Exports",
                variant="sapphire",
                parent=self.storage_card,
                tooltip="Reconcile pending or interrupted History export receipts",
                min_height=28,
            )
            self.btn_retry_pending_exports.setVisible(False)
            self.btn_retry_pending_exports.clicked.connect(lambda _c=False: self.retry_pending_exports())
            st_layout.addWidget(self.btn_retry_pending_exports)
            side_layout.addWidget(self.storage_card)

            side_layout.addStretch(1)

            # Visually separated Destructive History Actions
            clean_hdr = QLabel("<b>HISTORY CLEANUP</b>")
            clean_hdr.setStyleSheet("font-size: 10px; color: #FFB8B8; background: transparent;")
            side_layout.addWidget(clean_hdr)

            self.delete_sel_btn = create_aqua_gel_button(
                "Delete Selected",
                variant="ruby",
                parent=self.sidebar_panel,
                tooltip="Delete the selected screenshot(s) from History (Delete key)",
                min_height=31,
            )
            self.delete_sel_btn.clicked.connect(lambda _c=False: self.delete_selected_items(confirm=True))
            side_layout.addWidget(self.delete_sel_btn)

            self.clear_non_fav_btn = create_aqua_gel_button(
                "Clear Non-Favorites",
                variant="glass",
                parent=self.sidebar_panel,
                tooltip="Remove all non-favorite captures while keeping ★ Favorites",
                min_height=31,
            )
            self.clear_non_fav_btn.clicked.connect(
                lambda _c=False: self.prompt_clear_history(confirm=True, keep_favorites=True)
            )
            side_layout.addWidget(self.clear_non_fav_btn)

            self.clear_btn = create_aqua_gel_button(
                "Clear History...",
                variant="ruby",
                parent=self.sidebar_panel,
                tooltip="Delete all managed screenshots in History",
                min_height=31,
            )
            self.clear_btn.clicked.connect(lambda _c=False: self.prompt_clear_history(confirm=True))
            side_layout.addWidget(self.clear_btn)

            body_layout.addWidget(self.sidebar_panel)

            # 2B & 2C. Center Gallery & Right Inspector Splitter
            self.main_splitter = QSplitter(Qt.Orientation.Horizontal, self)
            self.main_splitter.setHandleWidth(8)
            self.main_splitter.setChildrenCollapsible(False)

            # 2B. Center Screenshot Gallery (`self.gallery_panel`)
            self.gallery_panel = AquaGlassPanel(self, radius=16.0, tint_style="dialog", deep_veil_alpha=104)
            gal_layout = QVBoxLayout(self.gallery_panel)
            gal_layout.setContentsMargins(10, 10, 10, 10)
            gal_layout.setSpacing(8)

            self.grid_list = HistoryGalleryListWidget(self.gallery_panel)
            self.card_delegate = HistoryCardDelegate(self, self.grid_list)
            self.grid_list.setItemDelegate(self.card_delegate)
            self.grid_list.setViewMode(QListWidget.ViewMode.IconMode)
            self.grid_list.setIconSize(QSize(196, 114))
            self.grid_list.setGridSize(QSize(222, 186))
            self.grid_list.setResizeMode(QListWidget.ResizeMode.Adjust)
            self.grid_list.setMovement(QListWidget.Movement.Static)
            self.grid_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            self.grid_list.setUniformItemSizes(True)
            self.grid_list.setWordWrap(True)
            self.grid_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.grid_list.customContextMenuRequested.connect(self._show_context_menu)
            self.grid_list.itemSelectionChanged.connect(self._on_selection_changed)
            self.grid_list.itemDoubleClicked.connect(lambda _it: self.reopen_current_in_editor())
            try:
                sb = self.grid_list.verticalScrollBar()
                if sb is not None and hasattr(sb, "valueChanged"):
                    sb.valueChanged.connect(lambda _v: self._prioritize_visible_thumbnails())
            except Exception:
                pass
            gal_layout.addWidget(self.grid_list, 1)

            # Clean Empty / No-Results State Card inside Gallery
            self.empty_state_card = AquaGlassPanel(self.gallery_panel, radius=14.0, tint_style="well", deep_veil_alpha=0)
            emp_layout = QVBoxLayout(self.empty_state_card)
            emp_layout.setContentsMargins(24, 24, 24, 24)
            emp_layout.setSpacing(8)
            self.empty_title_lbl = QLabel("<b>No Captures in History Yet</b>")
            self.empty_title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.empty_title_lbl.setStyleSheet("font-size: 15px; color: #9CF6FF; background: transparent;")
            emp_layout.addWidget(self.empty_title_lbl)

            self.empty_desc_lbl = QLabel(
                "Saved, copied, pinned, or OCR-recognized screenshots will appear here automatically."
            )
            self.empty_desc_lbl.setWordWrap(True)
            self.empty_desc_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.empty_desc_lbl.setStyleSheet("font-size: 12px; color: #CBEFFF; background: transparent;")
            emp_layout.addWidget(self.empty_desc_lbl)

            emp_btn_row = QHBoxLayout()
            emp_btn_row.addStretch(1)
            self.reset_filters_btn = create_aqua_gel_button(
                "Reset Search & Filters",
                variant="sapphire",
                parent=self.empty_state_card,
                tooltip="Clear search query and return to All Captures",
                min_height=32,
            )
            self.reset_filters_btn.clicked.connect(self._reset_search_and_filters)
            emp_btn_row.addWidget(self.reset_filters_btn)
            emp_btn_row.addStretch(1)
            emp_layout.addLayout(emp_btn_row)
            self.empty_state_card.setVisible(False)
            gal_layout.addWidget(self.empty_state_card)

            self.main_splitter.addWidget(self.gallery_panel)

            # 2C. Right Preview & Actions Inspector Panel (`self.preview_panel`)
            self.preview_panel = AquaGlassPanel(self, radius=16.0, tint_style="dialog", deep_veil_alpha=96)
            self.inspector_panel = self.preview_panel
            self.list_widget = self.grid_list
            self.preview_panel.setMinimumWidth(346)
            prev_layout = QVBoxLayout(self.preview_panel)
            prev_layout.setContentsMargins(12, 12, 12, 12)
            prev_layout.setSpacing(8)

            self.preview_title = QLabel("<b>Select a capture</b>")
            self.preview_title.setWordWrap(True)
            self.preview_title.setStyleSheet("font-size: 14px; color: #9EF6FF; background: transparent;")
            prev_layout.addWidget(self.preview_title)

            # Recessed dark glass preview well preserving screenshot aspect ratio
            self.preview_well = AquaGlassPanel(self.preview_panel, radius=12.0, tint_style="well", deep_veil_alpha=0)
            well_layout = QVBoxLayout(self.preview_well)
            well_layout.setContentsMargins(6, 6, 6, 6)
            self.preview_img_lbl = QLabel(self.preview_well)
            self.preview_img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.preview_img_lbl.setMinimumSize(300, 190)
            self.preview_img_lbl.setStyleSheet("background: transparent; color: #9EDFFF; font-size: 12px;")
            well_layout.addWidget(self.preview_img_lbl, 1)
            prev_layout.addWidget(self.preview_well, 2)

            self.meta_label = QLabel("")
            self.meta_label.setWordWrap(True)
            self.meta_label.setStyleSheet(
                "font-size: 11px; color: #D4F6FF; background: rgba(4, 24, 48, 165); "
                "border: 1px solid rgba(95, 225, 255, 105); border-radius: 9px; padding: 6px 8px;"
            )
            prev_layout.addWidget(self.meta_label)

            # Recognized Text (OCR) Glass Card
            self.ocr_card = AquaGlassPanel(self.preview_panel, radius=12.0, tint_style="well", deep_veil_alpha=0)
            ocr_layout = QVBoxLayout(self.ocr_card)
            ocr_layout.setContentsMargins(8, 7, 8, 8)
            ocr_layout.setSpacing(5)

            ocr_hdr_row = QHBoxLayout()
            ocr_hdr_lbl = QLabel("<b>Recognized Text (OCR)</b>")
            ocr_hdr_lbl.setStyleSheet("font-size: 11px; color: #98F4FF; background: transparent;")
            ocr_hdr_row.addWidget(ocr_hdr_lbl)
            ocr_hdr_row.addStretch(1)
            self.ocr_status_badge = QLabel("Not indexed")
            self.ocr_status_badge.setStyleSheet("font-size: 10px; color: #9CE8FF; background: transparent;")
            ocr_hdr_row.addWidget(self.ocr_status_badge)
            ocr_layout.addLayout(ocr_hdr_row)

            self.ocr_preview = QPlainTextEdit(self.ocr_card)
            self.ocr_preview.setReadOnly(True)
            self.ocr_preview.setPlaceholderText("No recognized text indexed for this capture yet.")
            self.ocr_preview.setMinimumHeight(68)
            ocr_layout.addWidget(self.ocr_preview, 1)
            prev_layout.addWidget(self.ocr_card, 1)

            # Logically Grouped Frutiger Aqua Gel Action Buttons
            # Primary Row: Pin, Reopen in Editor, Copy Image
            act_row1 = QHBoxLayout()
            act_row1.setSpacing(6)
            self.btn_pin = create_aqua_gel_button(
                "Pin",
                variant="sapphire",
                parent=self.preview_panel,
                tooltip="Pin this screenshot to the desktop (or focus if already pinned)",
                min_height=32,
            )
            self.btn_pin.clicked.connect(lambda _c=False: self.pin_current_entry())
            act_row1.addWidget(self.btn_pin)

            self.btn_edit = create_aqua_gel_button(
                "Reopen in Editor",
                variant="emerald",
                parent=self.preview_panel,
                tooltip="Reopen this screenshot in the Prismwake annotation editor",
                min_height=32,
            )
            self.btn_edit.clicked.connect(lambda _c=False: self.reopen_current_in_editor())
            act_row1.addWidget(self.btn_edit)

            self.btn_hdr_studio = create_aqua_gel_button(
                "✦ HDR Studio",
                variant="emerald",
                parent=self.preview_panel,
                tooltip="Reopen retained HDR float source & non-destructive recipe in HDR Studio",
                min_height=32,
            )
            self.btn_hdr_studio.clicked.connect(lambda _c=False: self.reopen_current_in_hdr_studio())
            act_row1.addWidget(self.btn_hdr_studio)

            self.btn_copy_img = create_aqua_gel_button(
                "Copy Image",
                variant="sapphire",
                parent=self.preview_panel,
                tooltip="Copy full-resolution screenshot image to clipboard",
                min_height=32,
            )
            self.btn_copy_img.clicked.connect(lambda _c=False: self.copy_current_image())
            act_row1.addWidget(self.btn_copy_img)
            prev_layout.addLayout(act_row1)

            # Secondary Row 1: Favorite, Copy Text, Save As...
            act_row2 = QHBoxLayout()
            act_row2.setSpacing(6)
            self.btn_fav = create_aqua_gel_button(
                "★ Favorite",
                variant="glass",
                parent=self.preview_panel,
                tooltip="Toggle ★ Favorite status (protected from automatic retention cleanup)",
                min_height=31,
            )
            self.btn_fav.clicked.connect(lambda _c=False: self.toggle_current_favorite())
            act_row2.addWidget(self.btn_fav)

            self.btn_copy_txt = create_aqua_gel_button(
                "Copy Text",
                variant="glass",
                parent=self.preview_panel,
                tooltip="Copy recognized OCR text (or run background OCR if not indexed yet)",
                min_height=31,
            )
            self.btn_copy_txt.clicked.connect(lambda _c=False: self.copy_current_text())
            act_row2.addWidget(self.btn_copy_txt)

            self.btn_save_as = create_aqua_gel_button(
                "Save As...",
                variant="glass",
                parent=self.preview_panel,
                tooltip="Export a copy of this screenshot to a chosen folder",
                min_height=31,
            )
            self.btn_save_as.clicked.connect(lambda _c=False: self.save_current_as())
            act_row2.addWidget(self.btn_save_as)
            prev_layout.addLayout(act_row2)

            # Secondary Row 2 + Visually Separated Destructive Delete
            act_row3 = QHBoxLayout()
            act_row3.setSpacing(6)
            self.btn_rename = create_aqua_gel_button(
                "Rename",
                variant="glass",
                parent=self.preview_panel,
                tooltip="Set or edit a custom searchable title for this screenshot",
                min_height=31,
            )
            self.btn_rename.clicked.connect(lambda _c=False: self.rename_current_entry())
            act_row3.addWidget(self.btn_rename)

            self.btn_folder = create_aqua_gel_button(
                "Open Location",
                variant="glass",
                parent=self.preview_panel,
                tooltip="Reveal screenshot file in Explorer / file manager",
                min_height=31,
            )
            self.btn_folder.clicked.connect(lambda _c=False: self.open_current_file_location())
            act_row3.addWidget(self.btn_folder)

            self.btn_del = create_aqua_gel_button(
                "Delete",
                variant="ruby",
                parent=self.preview_panel,
                tooltip="Delete selected screenshot from History (Delete key)",
                min_height=31,
            )
            self.btn_del.clicked.connect(lambda _c=False: self.delete_selected_items(confirm=True))
            act_row3.addWidget(self.btn_del)
            prev_layout.addLayout(act_row3)

            # HDR Studio Source Cleanup & Multi-Item Batch Re-Export Row
            act_row4 = QHBoxLayout()
            act_row4.setSpacing(6)
            self.btn_batch_reexport = create_aqua_gel_button(
                "Batch Re-Export...",
                variant="sapphire",
                parent=self.preview_panel,
                tooltip="Open the asynchronous Batch Re-Export workflow for selected captures",
                min_height=30,
            )
            self.btn_batch_reexport.clicked.connect(lambda _c=False: self.open_batch_reexport_dialog())
            act_row4.addWidget(self.btn_batch_reexport)

            self.btn_cleanup_hdr = create_aqua_gel_button(
                "Free HDR Source",
                variant="glass",
                parent=self.preview_panel,
                tooltip="Permanently delete only the managed .exr HDR float source while keeping the SDR screenshot card",
                min_height=30,
            )
            self.btn_cleanup_hdr.clicked.connect(lambda _c=False: self.cleanup_current_hdr_source(confirm=True))
            act_row4.addWidget(self.btn_cleanup_hdr)
            prev_layout.addLayout(act_row4)

            self.main_splitter.addWidget(self.preview_panel)
            self.main_splitter.setSizes([560, 360])
            body_layout.addWidget(self.main_splitter, 1)
            outer_layout.addLayout(body_layout, 1)

            # Keyboard shortcuts
            del_sc = QShortcut(QKeySequence(Qt.Key.Key_Delete), self)
            del_sc.activated.connect(lambda: self.delete_selected_items(confirm=True))
            find_sc = QShortcut(QKeySequence("Ctrl+F"), self)
            find_sc.activated.connect(self.search_edit.setFocus)

        def _apply_stylesheet(self) -> None:
            th_spec = get_history_aqua_theme_spec(self._aqua_theme)
            b_r, b_g, b_b = th_spec["border_rgb"]
            self.setStyleSheet(
                f"""
                QDialog {{
                    background: #06182E;
                    color: #EAF8FF;
                    font-family: 'Segoe UI', sans-serif;
                }}
                QLabel {{
                    color: #E2F7FF;
                    font-size: 12px;
                }}
                QLineEdit, QComboBox, QPlainTextEdit {{
                    background-color: rgba(4, 18, 36, 218);
                    color: #F4FCFF;
                    border: 1px solid rgba({b_r}, {b_g}, {b_b}, 155);
                    border-radius: 9px;
                    padding: 6px 10px;
                    font-size: 12px;
                    selection-background-color: rgba(0, 195, 255, 165);
                }}
                QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{
                    border: 1.5px solid rgba(165, 248, 255, 235);
                    background-color: rgba(6, 24, 48, 235);
                }}
                QListWidget {{
                    background: transparent;
                    border: none;
                    outline: none;
                }}
                QSplitter::handle {{
                    background: rgba({b_r}, {b_g}, {b_b}, 45);
                    border-radius: 3px;
                }}
                QScrollBar:vertical {{
                    background: rgba(4, 16, 32, 150);
                    width: 10px;
                    margin: 2px;
                    border-radius: 5px;
                }}
                QScrollBar::handle:vertical {{
                    background: rgba({b_r}, {b_g}, {b_b}, 145);
                    min-height: 28px;
                    border-radius: 4px;
                }}
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                    height: 0px;
                }}
                """
            )

        # -----------------------------------------------------------------
        # Live Theme, Animation Intensity & Lifecycle Management
        # -----------------------------------------------------------------
        def apply_aqua_theme_and_config(
            self,
            *,
            aqua_theme: Optional[str] = None,
            animation_intensity: Optional[str] = None,
            glass_transparency: Optional[int] = None,
            safe_mode: Optional[bool] = None,
            disable_continuous_animations: Optional[bool] = None,
        ) -> None:
            if aqua_theme is not None:
                self._aqua_theme_display = str(aqua_theme)
                self._aqua_theme = normalize_history_aqua_theme(aqua_theme)
            if animation_intensity is not None:
                self._animation_intensity = str(animation_intensity).strip().lower()
            if glass_transparency is not None:
                gt_f = float(glass_transparency)
                self._glass_transparency_float = gt_f if gt_f <= 1.0 else (gt_f / 100.0)
                self._glass_transparency = max(10, min(95, int(round(gt_f * 100.0)) if gt_f <= 1.0 else int(gt_f)))
            if safe_mode is not None:
                self._safe_mode = bool(safe_mode)
            if disable_continuous_animations is not None:
                self._disable_continuous = bool(disable_continuous_animations)

            tk = _resolve_prismwake_toolkit()
            director_cls = tk.get("AeroAnimationDirector")
            if director_cls is not None:
                director = director_cls.instance()
                director.set_theme(self._aqua_theme)
                director.set_transparency(self._glass_transparency)
                eff_int = "off" if (self._safe_mode or self._disable_continuous) else self._animation_intensity
                director.set_intensity(eff_int)

            self._apply_stylesheet()
            self._cached_base_pix = None
            self._water_dirty = True
            for panel in (
                self.header_panel,
                self.sidebar_panel,
                self.storage_card,
                self.gallery_panel,
                self.empty_state_card,
                self.preview_panel,
                self.preview_well,
                self.ocr_card,
            ):
                panel.invalidate_glass_cache()
            self.grid_list.viewport().update()
            self.update()

        def on_animation_tick(self) -> None:
            if not self.isVisible() or self.isMinimized():
                return
            self._water_dirty = True
            self.update()

        def on_animations_disabled(self) -> None:
            self._water_dirty = True
            for child in self.findChildren(QWidget):
                if hasattr(child, "reset_animation_state"):
                    child.reset_animation_state()
            if self.isVisible():
                self.update()

        def on_transparency_changed(self) -> None:
            tk = _resolve_prismwake_toolkit()
            director_cls = tk.get("AeroAnimationDirector")
            if director_cls is not None:
                director = director_cls.instance()
                self._aqua_theme = normalize_history_aqua_theme(getattr(director, "theme", self._aqua_theme))
                self._glass_transparency = int(getattr(director, "transparency", self._glass_transparency))
            self._apply_stylesheet()
            self._cached_base_pix = None
            self._water_dirty = True
            for panel in (
                self.header_panel,
                self.sidebar_panel,
                self.storage_card,
                self.gallery_panel,
                self.empty_state_card,
                self.preview_panel,
                self.preview_well,
                self.ocr_card,
            ):
                panel.invalidate_glass_cache()
            if self.isVisible():
                self.grid_list.viewport().update()
                self.update()

        @staticmethod
        def _qobject_alive(obj: Any) -> bool:
            if obj is None:
                return False
            try:
                from PyQt6 import sip  # type: ignore
                if hasattr(sip, "isdeleted"):
                    return not bool(sip.isdeleted(obj))
            except RuntimeError:
                return False
            except ImportError:
                pass
            return True

        def _safe_stop_qtimer(self, timer: Any) -> None:
            if self._qobject_alive(timer):
                try:
                    timer.stop()
                except RuntimeError:
                    pass

        def cleanup_resources(self) -> None:
            self._closing = True
            self._safe_stop_qtimer(getattr(self, "_search_timer", None))
            self._safe_stop_qtimer(getattr(self, "_thumb_batch_timer", None))
            with self._async_lock:
                self._preview_load_gen += 1
                self._gallery_load_gen += 1
                self._pending_preview_request = None
                self._pending_thumb_rows.clear()
                self._inflight_thumb_cids.clear()
                self._completed_preview_decodes.clear()
                self._completed_thumb_decodes.clear()
            self._preview_worker_event.set()
            self._thumb_worker_event.set()
            for th in (self._preview_worker_thread, self._thumb_worker_thread):
                if th is not None and th.is_alive() and th is not threading.current_thread():
                    th.join(timeout=0.15)
            tk = _resolve_prismwake_toolkit()
            director_cls = tk.get("AeroAnimationDirector")
            if director_cls is not None:
                director_cls.instance().unregister_surface(self)
            for child in self.findChildren(QWidget):
                if hasattr(child, "reset_animation_state"):
                    child.reset_animation_state()
            self._cached_base_pix = None
            self._cached_water_frame = None
            if self._optical_renderer is not None and hasattr(self._optical_renderer, "clear_backdrop"):
                self._optical_renderer.clear_backdrop()

        def showEvent(self, event: Any) -> None:
            self._closing = False
            self._water_dirty = True
            super().showEvent(event)
            tk = _resolve_prismwake_toolkit()
            director_cls = tk.get("AeroAnimationDirector")
            if director_cls is not None:
                director = director_cls.instance()
                director.register_surface(self)
                director.notify_visibility_changed()
            self._prioritize_visible_thumbnails()

        def hideEvent(self, event: Any) -> None:
            self._safe_stop_qtimer(getattr(self, "_thumb_batch_timer", None))
            self.on_animations_disabled()
            super().hideEvent(event)
            tk = _resolve_prismwake_toolkit()
            director_cls = tk.get("AeroAnimationDirector")
            if director_cls is not None:
                director_cls.instance().notify_visibility_changed()

        def closeEvent(self, event: Any) -> None:
            self.cleanup_resources()
            super().closeEvent(event)

        def resizeEvent(self, event: Any) -> None:
            self._cached_base_pix = None
            self._water_dirty = True
            super().resizeEvent(event)
            if self._view_mode == "list":
                self.grid_list.viewport().update()
            self._prioritize_visible_thumbnails()
            self._rescale_active_preview_pixmap()

        def paintEvent(self, event: Any) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

            w = max(1, self.width())
            h = max(1, self.height())
            rect = QRectF(self.rect()).adjusted(4.0, 4.0, -4.0, -4.0)

            tk = _resolve_prismwake_toolkit()
            director_cls = tk.get("AeroAnimationDirector")
            director = director_cls.instance() if director_cls is not None else None
            eff_scale = (
                0.0
                if (self._safe_mode or self._disable_continuous)
                else (float(director.scale) if director is not None else 0.0)
            )
            t_sec = float(director.elapsed_seconds()) if (director is not None and eff_scale > 0.0) else 0.0
            theme_key = getattr(director, "theme", self._aqua_theme) if director is not None else self._aqua_theme
            trans_val = int(getattr(director, "transparency", self._glass_transparency)) if director is not None else self._glass_transparency

            if (
                self._cached_base_pix is None
                or self._cached_base_pix.size() != self.size()
                or self._cached_theme_key != theme_key
                or self._cached_trans_val != trans_val
            ):
                base_pix = QPixmap(w, h)
                base_pix.fill(Qt.GlobalColor.transparent)
                bp = QPainter(base_pix)
                bp.setRenderHint(QPainter.RenderHint.Antialiasing)
                draw_base = tk.get("draw_frutiger_glass_base")
                if draw_base is not None:
                    draw_base(bp, rect, radius=18.0, frosted_pixmap=None, tint_style="dialog")
                else:
                    th_spec = get_history_aqua_theme_spec(theme_key)
                    dt_r, dt_g, dt_b = th_spec["dialog_top_rgb"]
                    db_r, db_g, db_b = th_spec["dialog_bot_rgb"]
                    g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
                    g.setColorAt(0.0, QColor(dt_r, dt_g, dt_b, 235))
                    g.setColorAt(1.0, QColor(db_r, db_g, db_b, 245))
                    bp.fillRect(rect, QBrush(g))
                veil_path = QPainterPath()
                veil_path.addRoundedRect(rect, 18.0, 18.0)
                bp.fillPath(veil_path, QColor(3, 20, 44, 96))
                bp.end()
                self._cached_base_pix = base_pix
                self._cached_theme_key = theme_key
                self._cached_trans_val = trans_val
                self._water_dirty = True

            if (
                self._water_dirty
                or self._cached_water_frame is None
                or self._cached_water_frame.size() != self.size()
                or self._cached_dlg_scale != eff_scale
            ):
                if self._cached_water_frame is None or self._cached_water_frame.size() != self.size():
                    self._cached_water_frame = QPixmap(w, h)
                self._cached_water_frame.fill(Qt.GlobalColor.transparent)
                fp = QPainter(self._cached_water_frame)
                fp.setRenderHint(QPainter.RenderHint.Antialiasing)
                fp.drawPixmap(0, 0, self._cached_base_pix)

                draw_dyn = tk.get("draw_frutiger_glass_Dynamic_Overlay")
                if draw_dyn is not None:
                    opt_qimg: Optional[QImage] = None
                    if eff_scale > 0.0 and self._optical_renderer is not None:
                        op_f = float(getattr(director, "opacity_factor", 0.42))
                        rgba_arr = self._optical_renderer.synthesize_rgba_field(
                            t_sec=t_sec,
                            intensity_scale=eff_scale,
                            opacity_factor=op_f,
                        )
                        gh, gw, _ = rgba_arr.shape
                        opt_qimg = QImage(
                            rgba_arr.data, gw, gh, gw * 4, QImage.Format.Format_RGBA8888
                        )
                    draw_dyn(
                        fp,
                        rect,
                        radius=18.0,
                        t_sec=t_sec,
                        intensity_scale=eff_scale,
                        wave_paths=self._wave_paths if eff_scale > 0.0 else None,
                        optical_qimage=opt_qimg,
                    )
                fp.end()
                self._cached_dlg_scale = eff_scale
                self._water_dirty = False

            if self._cached_water_frame is not None:
                dirty_rc = event.rect()
                painter.drawPixmap(dirty_rc, self._cached_water_frame, dirty_rc)
            painter.end()

        # -----------------------------------------------------------------
        # Asynchronous Thumbnail & Full-Preview Decoding + Bounded LRU Caches
        # -----------------------------------------------------------------
        @staticmethod
        def _pil_to_rgba_buffer(pil_img: Image.Image) -> Tuple[int, int, bytes]:
            rgba = pil_img.convert("RGBA")
            return rgba.width, rgba.height, rgba.tobytes("raw", "RGBA")

        @staticmethod
        def _rgba_bytes_to_qpixmap(width: int, height: int, rgba_bytes: bytes) -> QPixmap:
            qimg = QImage(rgba_bytes, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
            return QPixmap.fromImage(qimg)

        @classmethod
        def _pil_to_qpixmap(cls, pil_img: Image.Image) -> QPixmap:
            w, h, data = cls._pil_to_rgba_buffer(pil_img)
            return cls._rgba_bytes_to_qpixmap(w, h, data)

        def get_cached_entry_meta(self, capture_id: str) -> Optional[HistoryEntry]:
            if not capture_id:
                return None
            return self._entry_meta_by_id.get(capture_id)

        def get_cached_thumbnail_pixmap(self, capture_id: str) -> Optional[QPixmap]:
            """Pure in-memory LRU lookup for gallery thumbnails (safe inside paint())."""
            if not capture_id:
                return None
            pm = self._thumb_pixmap_cache.get(capture_id)
            if pm is not None:
                self._thumb_pixmap_cache.move_to_end(capture_id)
            return pm

        def _cache_thumb_pixmap(self, capture_id: str, pm: QPixmap) -> None:
            self._thumb_pixmap_cache[capture_id] = pm
            self._thumb_pixmap_cache.move_to_end(capture_id)
            while len(self._thumb_pixmap_cache) > self.THUMB_CACHE_CAPACITY:
                self._thumb_pixmap_cache.popitem(last=False)

        def _cache_preview_pixmap(self, capture_id: str, pm: QPixmap) -> None:
            self._preview_pixmap_cache[capture_id] = pm
            self._preview_pixmap_cache.move_to_end(capture_id)
            while len(self._preview_pixmap_cache) > self.PREVIEW_CACHE_CAPACITY:
                self._preview_pixmap_cache.popitem(last=False)

        def _load_thumbnail_pixmap_immediate(self, capture_id: str) -> Optional[QPixmap]:
            """Load or retrieve cached thumbnail on the GUI thread for instant selection preview."""
            cached = self.get_cached_thumbnail_pixmap(capture_id)
            if cached is not None and not cached.isNull():
                return cached
            thumb_pil = self.store.load_thumbnail_pil(capture_id)
            if thumb_pil is None:
                return None
            pm = self._pil_to_qpixmap(thumb_pil)
            self._last_thumb_pixmap_thread_id = threading.get_ident()
            self._cache_thumb_pixmap(capture_id, pm)
            return pm

        def ensure_thumbnail_pixmap(self, capture_id: str, *, item_row: int = -1) -> Optional[QPixmap]:
            """Return cached thumbnail QPixmap if present; otherwise schedule async decode."""
            pm = self.get_cached_thumbnail_pixmap(capture_id)
            if pm is not None and not pm.isNull():
                return pm
            self.request_thumbnail_async(capture_id, item_row=item_row, high_priority=True)
            return None

        def set_visible_row_range(self, start_row: int, end_row: int) -> None:
            """Explicitly set the visible gallery row range and re-prioritize pending thumbnails."""
            s = max(0, int(start_row))
            e = max(s, int(end_row))
            self._explicit_visible_range = (s, e)
            self._prioritize_visible_thumbnails()

        def _get_visible_row_range(self) -> Tuple[int, int]:
            total = self.grid_list.count()
            if total <= 0:
                return (0, 0)
            if self._explicit_visible_range is not None:
                s, e = self._explicit_visible_range
                return (max(0, min(total - 1, s)), max(0, min(total - 1, e)))
            try:
                vp_rect = self.grid_list.viewport().rect()
                vis_rows: List[int] = []
                if vp_rect.width() > 0 and vp_rect.height() > 0:
                    for r in range(total):
                        it = self.grid_list.item(r)
                        if it is not None:
                            rc = self.grid_list.visualItemRect(it)
                            if rc.isValid() and rc.intersects(vp_rect):
                                vis_rows.append(r)
                if vis_rows:
                    return (min(vis_rows), max(vis_rows))
                sb = self.grid_list.verticalScrollBar()
                if sb is not None and sb.maximum() > 0 and sb.value() > 0:
                    ratio = float(sb.value()) / float(max(1, sb.maximum()))
                    start_r = max(0, min(total - 1, int(round(ratio * max(0, total - self.INITIAL_VIEWPORT_THUMB_COUNT)))))
                    return (start_r, min(total - 1, start_r + self.INITIAL_VIEWPORT_THUMB_COUNT - 1))
            except Exception:
                pass
            return (0, min(total - 1, self.INITIAL_VIEWPORT_THUMB_COUNT - 1))

        def request_thumbnail_async(
            self,
            capture_id: str,
            *,
            item_row: int = -1,
            high_priority: bool = False,
        ) -> None:
            """Enqueue a capture_id for asynchronous off-GUI-thread thumbnail decoding."""
            if not capture_id or self._closing:
                return
            if capture_id in self._thumb_pixmap_cache:
                return
            gen = self._gallery_load_gen
            with self._async_lock:
                if capture_id in self._inflight_thumb_cids:
                    return
                for idx, (r_i, c_i, g_i) in enumerate(self._pending_thumb_rows):
                    if c_i == capture_id and g_i == gen:
                        if high_priority and idx > 0:
                            item_tup = self._pending_thumb_rows.pop(idx)
                            self._pending_thumb_rows.insert(0, (item_row if item_row >= 0 else item_tup[0], capture_id, gen))
                        return
                entry_tup = (item_row, capture_id, gen)
                if high_priority:
                    self._pending_thumb_rows.insert(0, entry_tup)
                else:
                    self._pending_thumb_rows.append(entry_tup)
            self._ensure_thumb_worker_running()
            if not self._thumb_batch_timer.isActive():
                self._thumb_batch_timer.start()

        def _prioritize_visible_thumbnails(self) -> None:
            vis_start, vis_end = self._get_visible_row_range()
            with self._async_lock:
                if not self._pending_thumb_rows:
                    return
                vis_bucket: List[Tuple[int, str, int]] = []
                off_bucket: List[Tuple[int, str, int]] = []
                for row_idx, cid, gen in self._pending_thumb_rows:
                    if vis_start <= row_idx <= vis_end:
                        vis_bucket.append((row_idx, cid, gen))
                    else:
                        off_bucket.append((row_idx, cid, gen))
                vis_bucket.sort(key=lambda t: t[0])
                self._pending_thumb_rows = vis_bucket + off_bucket
            self._ensure_thumb_worker_running()
            if not self._thumb_batch_timer.isActive():
                self._thumb_batch_timer.start()

        def _ensure_thumb_worker_running(self) -> None:
            if self._closing:
                return
            if self._thumb_worker_thread is None or not self._thumb_worker_thread.is_alive():
                self._thumb_worker_thread = threading.Thread(
                    target=self._thumb_decode_worker_loop,
                    name="PrismwakeHistoryThumbWorker",
                    daemon=True,
                )
                self._thumb_worker_thread.start()
            self._thumb_worker_event.set()

        def _thumb_decode_worker_loop(self) -> None:
            while not self._closing:
                item_tup: Optional[Tuple[int, str, int]] = None
                with self._async_lock:
                    if self._pending_thumb_rows:
                        item_tup = self._pending_thumb_rows.pop(0)
                        self._inflight_thumb_cids.add(item_tup[1])
                    else:
                        self._thumb_worker_event.clear()
                if item_tup is None:
                    self._thumb_worker_event.wait(timeout=0.05)
                    with self._async_lock:
                        if not self._pending_thumb_rows:
                            return
                    continue

                row_idx, cid, gen = item_tup
                try:
                    if self._closing or gen != self._gallery_load_gen:
                        continue
                    pil_img = self.store.load_thumbnail_pil(cid)
                    if self._closing or gen != self._gallery_load_gen:
                        continue
                    self._last_thumb_decode_thread_id = threading.get_ident()
                    self._bg_thumb_decode_count += 1
                    self._thumb_decode_order.append(cid)
                    if pil_img is not None:
                        w, h, rgba_bytes = self._pil_to_rgba_buffer(pil_img)
                        with self._async_lock:
                            self._completed_thumb_decodes.append((gen, row_idx, cid, w, h, rgba_bytes))
                        try:
                            self._thumbDecodedSignal.emit(gen)
                        except Exception:
                            pass
                finally:
                    with self._async_lock:
                        self._inflight_thumb_cids.discard(cid)

        def _ensure_preview_worker_running(self) -> None:
            if self._closing:
                return
            if self._preview_worker_thread is None or not self._preview_worker_thread.is_alive():
                self._preview_worker_thread = threading.Thread(
                    target=self._preview_decode_worker_loop,
                    name="PrismwakeHistoryPreviewWorker",
                    daemon=True,
                )
                self._preview_worker_thread.start()
            self._preview_worker_event.set()

        def _start_async_full_preview_load(self, capture_id: str, req_gen: int) -> None:
            if not capture_id or self._closing:
                return
            with self._async_lock:
                if self._pending_preview_request is not None and self._pending_preview_request[0] != req_gen:
                    self._cancelled_preview_decode_count += 1
                self._pending_preview_request = (req_gen, capture_id)
            self._ensure_preview_worker_running()
            if not self._thumb_batch_timer.isActive():
                self._thumb_batch_timer.start()

        def _preview_decode_worker_loop(self) -> None:
            while not self._closing:
                req: Optional[Tuple[int, str]] = None
                with self._async_lock:
                    if self._pending_preview_request is not None:
                        req = self._pending_preview_request
                        self._pending_preview_request = None
                        self._preview_worker_busy = True
                    else:
                        self._preview_worker_busy = False
                        self._preview_worker_event.clear()
                if req is None:
                    self._preview_worker_event.wait(timeout=0.05)
                    with self._async_lock:
                        if self._pending_preview_request is None:
                            self._preview_worker_busy = False
                            return
                    continue

                req_gen, cid = req
                try:
                    if self._closing or req_gen != self._preview_load_gen:
                        with self._async_lock:
                            self._cancelled_preview_decode_count += 1
                        continue

                    delay_rem = float(getattr(self, "_preview_decode_delay_sec", 0.0) or 0.0)
                    while delay_rem > 0.0 and not self._closing:
                        step = min(0.005, delay_rem)
                        time.sleep(step)
                        delay_rem -= step
                        if req_gen != self._preview_load_gen:
                            break

                    if self._closing or req_gen != self._preview_load_gen:
                        with self._async_lock:
                            self._cancelled_preview_decode_count += 1
                        continue

                    self._last_preview_decode_thread_id = threading.get_ident()
                    self._bg_preview_decode_count += 1
                    pil_img = self.store.load_full_image_pil(cid)
                    if self._closing:
                        continue
                    if req_gen != self._preview_load_gen:
                        with self._async_lock:
                            self._cancelled_preview_decode_count += 1
                            # Also queue stale entry so GUI-thread stale guard is exercised if drained
                            if pil_img is not None:
                                w, h, raw = self._pil_to_rgba_buffer(pil_img)
                                self._completed_preview_decodes.append((req_gen, cid, w, h, raw))
                        try:
                            self._previewDecodedSignal.emit(req_gen, cid)
                        except Exception:
                            pass
                        continue

                    if pil_img is not None:
                        w, h, rgba_bytes = self._pil_to_rgba_buffer(pil_img)
                        with self._async_lock:
                            self._completed_preview_decodes.append((req_gen, cid, w, h, rgba_bytes))
                    else:
                        with self._async_lock:
                            self._completed_preview_decodes.append((req_gen, cid, 0, 0, None))
                    try:
                        self._previewDecodedSignal.emit(req_gen, cid)
                    except Exception:
                        pass
                finally:
                    with self._async_lock:
                        if self._pending_preview_request is None:
                            self._preview_worker_busy = False

        def _on_preview_decoded_signal(self, _req_gen: int, _cid: str) -> None:
            self._drain_completed_preview_decodes()

        def _on_thumb_decoded_signal(self, _gen: int) -> None:
            self._drain_completed_thumb_decodes()

        def _drain_completed_preview_decodes(self) -> None:
            if self._closing or threading.get_ident() != self._gui_thread_id:
                return
            with self._async_lock:
                if not self._completed_preview_decodes:
                    return
                items = list(self._completed_preview_decodes)
                self._completed_preview_decodes.clear()

            for req_gen, cid, w, h, rgba_bytes in items:
                if self._closing or req_gen != self._preview_load_gen or self.selected_capture_id != cid:
                    self._ignored_stale_preview_count += 1
                    continue
                if rgba_bytes is None or w <= 0 or h <= 0:
                    if self._current_preview_full_pixmap is None:
                        self._current_preview_stage = "missing"
                        self.preview_img_lbl.clear()
                        self.preview_img_lbl.setText("Image file missing on disk")
                    continue
                full_pm = self._rgba_bytes_to_qpixmap(w, h, rgba_bytes)
                self._last_preview_gui_update_thread_id = threading.get_ident()
                self._cache_preview_pixmap(cid, full_pm)
                self._current_preview_full_pixmap = full_pm
                self._current_preview_is_thumbnail = False
                self._current_preview_stage = "full"
                self._current_preview_cid = cid
                self._rescale_active_preview_pixmap()

        def _drain_completed_thumb_decodes(self) -> None:
            if self._closing or threading.get_ident() != self._gui_thread_id:
                return
            with self._async_lock:
                if not self._completed_thumb_decodes:
                    return
                batch = self._completed_thumb_decodes[: self.THUMB_GUI_DRAIN_BATCH]
                self._completed_thumb_decodes = self._completed_thumb_decodes[self.THUMB_GUI_DRAIN_BATCH :]

            updated_any = False
            for gen, row_idx, cid, w, h, rgba_bytes in batch:
                if self._closing or gen != self._gallery_load_gen or rgba_bytes is None or w <= 0 or h <= 0:
                    continue
                pm = self._rgba_bytes_to_qpixmap(w, h, rgba_bytes)
                self._last_thumb_pixmap_thread_id = threading.get_ident()
                self._cache_thumb_pixmap(cid, pm)
                target_item = None
                if 0 <= row_idx < self.grid_list.count():
                    cand = self.grid_list.item(row_idx)
                    if cand is not None and str(cand.data(Qt.ItemDataRole.UserRole) or "") == cid:
                        target_item = cand
                if target_item is None:
                    for r in range(self.grid_list.count()):
                        cand = self.grid_list.item(r)
                        if cand is not None and str(cand.data(Qt.ItemDataRole.UserRole) or "") == cid:
                            target_item = cand
                            break
                if target_item is not None:
                    target_item.setData(HistoryCardDelegate.ROLE_THUMB_PIXMAP, pm)
                    target_item.setIcon(QIcon(pm))
                    updated_any = True
                if cid == self.selected_capture_id and self._current_preview_full_pixmap is None:
                    self._current_preview_full_pixmap = pm
                    self._current_preview_is_thumbnail = True
                    self._current_preview_stage = "thumbnail"
                    self._rescale_active_preview_pixmap()

            if updated_any:
                self.grid_list.viewport().update()

        def _drain_async_decodes_on_gui_thread(self) -> None:
            if self._closing:
                self._thumb_batch_timer.stop()
                return
            self._drain_completed_preview_decodes()
            self._drain_completed_thumb_decodes()
            with self._async_lock:
                has_more = bool(
                    self._pending_thumb_rows
                    or self._inflight_thumb_cids
                    or self._completed_thumb_decodes
                    or self._pending_preview_request is not None
                    or self._preview_worker_busy
                    or self._completed_preview_decodes
                )
            if not has_more:
                self._thumb_batch_timer.stop()

        def _process_next_thumbnail_batch(self) -> None:
            self._drain_async_decodes_on_gui_thread()

        def wait_for_async_preview(self, timeout: float = 2.0) -> bool:
            """Wait for pending background full-resolution preview decode and apply on GUI thread."""
            deadline = time.perf_counter() + max(0.05, float(timeout))
            while time.perf_counter() < deadline:
                with self._async_lock:
                    has_pending = self._pending_preview_request is not None
                if has_pending:
                    self._ensure_preview_worker_running()
                self._drain_completed_preview_decodes()
                app = QApplication.instance()
                if app is not None:
                    app.processEvents()
                with self._async_lock:
                    busy = (
                        self._pending_preview_request is not None
                        or self._preview_worker_busy
                        or bool(self._completed_preview_decodes)
                    )
                if not busy and self._current_preview_stage in ("full", "missing", "empty"):
                    return self._current_preview_stage == "full"
                time.sleep(0.005)
            self._drain_completed_preview_decodes()
            return self._current_preview_stage == "full"

        def wait_for_async_thumbnails(self, timeout: float = 2.0) -> int:
            """Wait for pending background gallery thumbnail decodes and apply on GUI thread."""
            deadline = time.perf_counter() + max(0.05, float(timeout))
            while time.perf_counter() < deadline:
                with self._async_lock:
                    has_pending = bool(self._pending_thumb_rows)
                if has_pending:
                    self._ensure_thumb_worker_running()
                self._drain_completed_thumb_decodes()
                app = QApplication.instance()
                if app is not None:
                    app.processEvents()
                with self._async_lock:
                    busy = bool(
                        self._pending_thumb_rows
                        or self._inflight_thumb_cids
                        or self._completed_thumb_decodes
                    )
                if not busy:
                    break
                time.sleep(0.005)
            self._drain_completed_thumb_decodes()
            return len(self._thumb_pixmap_cache)

        # -----------------------------------------------------------------
        # Filtering, Sorting, Searching & View Modes
        # -----------------------------------------------------------------
        def _on_search_text_edited(self, text: str) -> None:
            self.clear_search_btn.setVisible(bool(str(text or "").strip()))
            self._search_timer.start()

        def _reset_search_and_filters(self) -> List[HistoryEntry]:
            self._search_timer.stop()
            self.search_edit.blockSignals(True)
            self.search_edit.setText("")
            self.search_edit.blockSignals(False)
            self.clear_search_btn.setVisible(False)
            return self.set_filter_mode("all")

        def set_search_query(self, query: str) -> List[HistoryEntry]:
            self._search_timer.stop()
            clean = str(query or "")
            self.search_edit.blockSignals(True)
            self.search_edit.setText(clean)
            self.search_edit.blockSignals(False)
            self.clear_search_btn.setVisible(bool(clean.strip()))
            return self.refresh_gallery()

        def set_filter_mode(self, mode: str) -> List[HistoryEntry]:
            target = str(mode or "all").strip().lower()
            if target not in ("all", "favorites", "recent", "with_text"):
                target = "all"
            self._current_filter = target
            for code, btn in self.category_buttons.items():
                btn.blockSignals(True)
                btn.setChecked(code == target)
                btn.blockSignals(False)
                btn.update()
            for i in range(self.nav_list.count()):
                it = self.nav_list.item(i)
                if it is not None and str(it.data(Qt.ItemDataRole.UserRole) or "") == target:
                    self.nav_list.blockSignals(True)
                    self.nav_list.setCurrentRow(i)
                    self.nav_list.blockSignals(False)
                    break
            return self.refresh_gallery()

        def set_sort_mode(self, sort_by: str) -> List[HistoryEntry]:
            idx = self.sort_combo.findData(str(sort_by or "newest"))
            if idx >= 0:
                self.sort_combo.blockSignals(True)
                self.sort_combo.setCurrentIndex(idx)
                self.sort_combo.blockSignals(False)
            return self.refresh_gallery()

        @property
        def aqua_theme(self) -> str:
            return self._aqua_theme_display

        @property
        def animation_intensity(self) -> str:
            return self._animation_intensity

        @property
        def glass_transparency(self) -> float:
            return self._glass_transparency_float

        @property
        def view_mode(self) -> str:
            return self._view_mode

        def clear_search_and_filters(self) -> List[HistoryEntry]:
            return self._reset_search_and_filters()

        def clear_non_favorites(self, *, confirm: bool = False) -> int:
            return self.prompt_clear_history(confirm=confirm, keep_favorites=True)

        def request_new_capture(self) -> None:
            self.newCaptureRequested.emit()

        def set_view_mode(self, mode: str) -> str:
            norm = "list" if str(mode or "grid").strip().lower() == "list" else "grid"
            self._view_mode = norm
            self.view_grid_btn.blockSignals(True)
            self.view_list_btn.blockSignals(True)
            self.view_grid_btn.setChecked(norm == "grid")
            self.view_list_btn.setChecked(norm == "list")
            self.view_grid_btn.blockSignals(False)
            self.view_list_btn.blockSignals(False)
            self.view_grid_btn.update()
            self.view_list_btn.update()

            if norm == "list":
                self.grid_list.setViewMode(QListWidget.ViewMode.ListMode)
                self.grid_list.setIconSize(QSize(96, 54))
                self.grid_list.setGridSize(QSize(max(360, self.grid_list.viewport().width() - 18), 74))
            else:
                self.grid_list.setViewMode(QListWidget.ViewMode.IconMode)
                self.grid_list.setIconSize(QSize(196, 114))
                self.grid_list.setGridSize(QSize(222, 186))
            for i in range(self.grid_list.count()):
                it = self.grid_list.item(i)
                if it is not None:
                    it.setSizeHint(self.card_delegate.sizeHint(None, None))
            self.grid_list.viewport().update()
            return norm

        def _on_nav_changed(self, row: int) -> None:
            it = self.nav_list.item(row)
            if it is not None:
                code = str(it.data(Qt.ItemDataRole.UserRole) or "all")
                self.set_filter_mode(code)

        def _update_sidebar_counts_and_stats(self) -> None:
            counts = self.store.compute_category_counts()
            self.category_counts = dict(counts)
            self.current_entries = list(self._entries)
            if self._entries:
                self.empty_state_kind = "none"
            elif counts.get("all", 0) == 0:
                self.empty_state_kind = "empty"
            else:
                self.empty_state_kind = "no_results"
            base_labels = {
                "all": "All Captures",
                "favorites": "★ Favorites",
                "recent": "Recent (7 Days)",
                "with_text": "Recognized Text",
            }
            for code, btn in self.category_buttons.items():
                cnt = counts.get(code, 0)
                btn.setText(f"{base_labels.get(code, code)} ({cnt})")

            stats = self.store.compute_storage_stats()
            self.header_count_badge.setText(
                f"{stats.total_items} capture{'s' if stats.total_items != 1 else ''} • {stats.favorite_items} ★"
            )
            mode_labels = {
                "saved_or_copied": "Saved / Copied",
                "all_completed": "All Captures",
                "off": "Recording Off",
            }
            self.privacy_badge_lbl.setText(mode_labels.get(self.store.privacy_mode, self.store.privacy_mode))
            mb_ratio = stats.total_megabytes / max(1.0, float(self.store.max_storage_mb))
            item_ratio = stats.total_items / max(1.0, float(self.store.max_items))
            eff_ratio = max(mb_ratio, item_ratio)
            self.storage_meter_bar.set_usage(
                eff_ratio,
                f"{stats.total_megabytes:.1f} / {self.store.max_storage_mb} MB ({stats.total_items}/{self.store.max_items})",
            )
            self.storage_label.setText(
                f"Items: {stats.total_items} ({stats.favorite_items} ★, {stats.hdr_items_count} HDR)\n"
                f"HDR Sources: {stats.hdr_sources_megabytes:.2f} MB ({stats.editable_project_items_count} editable)\n"
                f"OCR Indexed: {stats.ocr_indexed_items}\n"
                f"Storage: {stats.total_megabytes:.2f} MB / {self.store.max_storage_mb} MB\n"
                f"Mode: {self.store.privacy_mode}"
            )
            self._update_recovery_status_widgets()

        def _update_recovery_status_widgets(self) -> None:
            pending_cnt = len(self.store.pending_export_receipts)
            unres_tx_cnt = len(self.store.unresolved_project_transactions)
            rep = self.store.last_reconciliation_report
            if pending_cnt > 0:
                rec_note = f" ({rep.reconciled_count} recovered)" if rep.reconciled_count > 0 else ""
                tx_note = (
                    f" • {unres_tx_cnt} unresolved project transaction{'s' if unres_tx_cnt != 1 else ''}"
                    if unres_tx_cnt > 0
                    else ""
                )
                self.recovery_status_label.setText(
                    f"⚠ {pending_cnt} pending export{'s' if pending_cnt != 1 else ''} awaiting commit{rec_note}{tx_note}"
                )
                self.recovery_status_label.setVisible(True)
                self.btn_retry_pending_exports.setText(f"Retry Pending Exports ({pending_cnt})")
                self.btn_retry_pending_exports.setVisible(True)
                self.btn_retry_pending_exports.setEnabled(True)
            elif unres_tx_cnt > 0:
                self.recovery_status_label.setText(
                    f"⚠ {unres_tx_cnt} unresolved project transaction{'s' if unres_tx_cnt != 1 else ''} awaiting recovery"
                )
                self.recovery_status_label.setVisible(True)
                self.btn_retry_pending_exports.setText(f"Recover Project State ({unres_tx_cnt})")
                self.btn_retry_pending_exports.setVisible(True)
                self.btn_retry_pending_exports.setEnabled(True)
            elif rep.reconciled_count > 0 or rep.skipped_deleted_count > 0 or rep.invalid_or_orphaned_count > 0:
                parts: List[str] = []
                if rep.reconciled_count > 0:
                    parts.append(f"Recovered {rep.reconciled_count} pending export{'s' if rep.reconciled_count != 1 else ''}")
                if rep.skipped_deleted_count > 0:
                    parts.append(f"{rep.skipped_deleted_count} deleted skipped")
                if rep.invalid_or_orphaned_count > 0:
                    parts.append(f"{rep.invalid_or_orphaned_count} orphaned cleaned")
                self.recovery_status_label.setText("✓ " + " • ".join(parts))
                self.recovery_status_label.setVisible(True)
                self.btn_retry_pending_exports.setText("Retry Pending Exports")
                self.btn_retry_pending_exports.setVisible(False)
                self.btn_retry_pending_exports.setEnabled(True)
            else:
                self.recovery_status_label.setText("No pending export receipts")
                self.recovery_status_label.setVisible(False)
                self.btn_retry_pending_exports.setText("Retry Pending Exports")
                self.btn_retry_pending_exports.setVisible(False)
                self.btn_retry_pending_exports.setEnabled(True)

        def reconcile_pending_exports_on_open(self, *, force_retry: bool = False) -> PendingExportReconciliationReport:
            self.store.wait_for_startup_reconciliation(timeout=0.35)
            if force_retry or self.store.pending_export_receipts:
                rep = self.store.reconcile_pending_exports_detailed(
                    _from_auto_lifecycle=not force_retry,
                    force_retry=force_retry,
                )
            else:
                rep = self.store.last_reconciliation_report
            self._update_recovery_status_widgets()
            return rep

        def retry_pending_exports(self) -> PendingExportReconciliationReport:
            tx_rec = 0
            if self.store.unresolved_project_transactions or (
                self.store.project_tx_journals_dir.is_dir()
                and any(self.store.project_tx_journals_dir.glob("project_tx_*.json"))
            ):
                tx_rec = self.store.recover_incomplete_project_transactions()
            rep = self.store.reconcile_pending_exports_detailed(
                _from_auto_lifecycle=False,
                force_retry=True,
            )
            self.refresh_gallery()
            if (
                tx_rec > 0
                and len(self.store.pending_export_receipts) == 0
                and len(self.store.unresolved_project_transactions) == 0
                and rep.reconciled_count == 0
            ):
                self.recovery_status_label.setText(
                    f"✓ Recovered {tx_rec} project transaction{'s' if tx_rec != 1 else ''}"
                )
                if hasattr(self.recovery_status_label, "setVisible"):
                    self.recovery_status_label.setVisible(True)
            return rep

        def refresh_gallery(self, preserve_capture_id: Optional[str] = None) -> List[HistoryEntry]:
            self._thumb_batch_timer.stop()
            target_cid = preserve_capture_id or self.selected_capture_id
            query = self.search_edit.text().strip()
            sort_mode = str(self.sort_combo.currentData() or "newest")
            self._entries = self.store.search_entries(
                query,
                filter_mode=self._current_filter,
                sort_by=sort_mode,
            )
            self._entry_meta_by_id = {e.capture_id: e for e in self._entries}

            with self._async_lock:
                self._gallery_load_gen += 1
                cur_gen = self._gallery_load_gen
                self._pending_thumb_rows.clear()
                self._completed_thumb_decodes.clear()

            self.grid_list.blockSignals(True)
            self.grid_list.clear()
            restore_row = 0
            card_sz = self.card_delegate.sizeHint(None, None)
            new_pending_rows: List[Tuple[int, str, int]] = []

            for idx, entry in enumerate(self._entries):
                if target_cid and entry.capture_id == target_cid:
                    restore_row = idx
                star = "★ " if entry.favorite else ""
                date_short = entry.date_iso.split(" ")[0] if entry.date_iso else ""
                caption = f"{star}{entry.display_title}\n{date_short} • {entry.width}×{entry.height}"
                item = QListWidgetItem(caption)
                item.setData(Qt.ItemDataRole.UserRole, entry.capture_id)
                item.setData(HistoryCardDelegate.ROLE_ENTRY_META, entry)
                item.setSizeHint(card_sz)

                cached_pm = self.get_cached_thumbnail_pixmap(entry.capture_id)
                if cached_pm is not None and not cached_pm.isNull():
                    item.setData(HistoryCardDelegate.ROLE_THUMB_PIXMAP, cached_pm)
                    item.setIcon(QIcon(cached_pm))
                else:
                    new_pending_rows.append((idx, entry.capture_id, cur_gen))

                self.grid_list.addItem(item)

            with self._async_lock:
                self._pending_thumb_rows = new_pending_rows

            self.grid_list.blockSignals(False)
            self._update_sidebar_counts_and_stats()

            if self.grid_list.count() > 0:
                self.empty_state_card.setVisible(False)
                self.grid_list.setVisible(True)
                self.grid_list.blockSignals(True)
                try:
                    if hasattr(self.grid_list, "clearSelection"):
                        self.grid_list.clearSelection()
                    self.grid_list.setCurrentRow(restore_row)
                    r_item = self.grid_list.item(restore_row)
                    if r_item is not None and not r_item.isSelected():
                        r_item.setSelected(True)
                finally:
                    self.grid_list.blockSignals(False)
                self._on_selection_changed()
                self._prioritize_visible_thumbnails()
            else:
                self.grid_list.setVisible(False)
                self.empty_state_card.setVisible(True)
                has_filter = bool(query or self._current_filter != "all")
                if has_filter:
                    self.empty_title_lbl.setText("<b>No Matching Captures Found</b>")
                    self.empty_desc_lbl.setText(
                        f"No captures matched your current filter ('{self._current_filter}') "
                        + (f"and search query ('{query}')." if query else ".")
                    )
                    self.reset_filters_btn.setVisible(True)
                else:
                    self.empty_title_lbl.setText("<b>No Captures in History Yet</b>")
                    self.empty_desc_lbl.setText(
                        "Saved, copied, pinned, or OCR-recognized screenshots will appear here automatically."
                    )
                    self.reset_filters_btn.setVisible(False)
                self._clear_preview()
            return list(self._entries)

        def _clear_preview(self) -> None:
            with self._async_lock:
                self._preview_load_gen += 1
                self._pending_preview_request = None
            self._current_preview_full_pixmap = None
            self._current_preview_is_thumbnail = False
            self._current_preview_stage = "empty"
            self._current_preview_cid = None
            self.preview_title.setText("<b>No capture selected</b>")
            self.preview_img_lbl.clear()
            self.preview_img_lbl.setText("No preview available")
            self.meta_label.setText("Select a screenshot card on the left to inspect its details and actions.")
            self.ocr_status_badge.setText("No selection")
            self.ocr_preview.setPlainText("")
            self.btn_fav.setText("★ Favorite")

        def _current_entry(self) -> Optional[HistoryEntry]:
            cur = self.grid_list.currentItem()
            items = self.grid_list.selectedItems()
            active_item = None
            if cur is not None and (cur.isSelected() or not items):
                active_item = cur
            elif items:
                active_item = items[-1]
            if active_item is None:
                return None
            cid = str(active_item.data(Qt.ItemDataRole.UserRole) or "")
            if not cid:
                return None
            return self._entry_meta_by_id.get(cid) or self.store.get_entry(cid)

        def _rescale_active_preview_pixmap(self) -> None:
            if self._current_preview_full_pixmap is None or self._current_preview_full_pixmap.isNull():
                return
            lbl_sz = self.preview_img_lbl.size() - QSize(12, 12)
            if lbl_sz.width() <= 300 and lbl_sz.height() <= 190:
                target_sz = QSize(max(lbl_sz.width(), 420), max(lbl_sz.height(), 260))
            else:
                target_sz = QSize(max(64, lbl_sz.width()), max(64, lbl_sz.height()))
            src_w = max(1, self._current_preview_full_pixmap.width())
            src_h = max(1, self._current_preview_full_pixmap.height())
            if self._current_preview_is_thumbnail:
                eff_sz = QSize(min(target_sz.width(), src_w), min(target_sz.height(), src_h))
            else:
                eff_sz = target_sz
            scaled = self._current_preview_full_pixmap.scaled(
                eff_sz,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.preview_img_lbl.setPixmap(scaled)

        def _on_selection_changed(self) -> None:
            entry = self._current_entry()
            if entry is None:
                self._clear_preview()
                return
            star = "★ " if entry.favorite else ""
            self.preview_title.setText(f"<b>{star}{entry.display_title}</b>")
            self.btn_fav.setText("★ Unfavorite" if entry.favorite else "★ Favorite")

            cid = entry.capture_id
            with self._async_lock:
                self._preview_load_gen += 1
                req_gen = self._preview_load_gen
                if self._pending_preview_request is not None:
                    self._cancelled_preview_decode_count += 1
                    self._pending_preview_request = None
            self._current_preview_cid = cid

            if cid in self._preview_pixmap_cache:
                self._preview_pixmap_cache.move_to_end(cid)
                self._current_preview_full_pixmap = self._preview_pixmap_cache[cid]
                self._current_preview_is_thumbnail = False
                self._current_preview_stage = "full"
                self._rescale_active_preview_pixmap()
            elif not entry.image_exists:
                self._current_preview_full_pixmap = None
                self._current_preview_is_thumbnail = False
                self._current_preview_stage = "missing"
                self.preview_img_lbl.clear()
                self.preview_img_lbl.setText("Image file missing on disk")
            else:
                # 1. Show the thumbnail immediately (preserving aspect ratio)
                thumb_pm = self._load_thumbnail_pixmap_immediate(cid)
                if thumb_pm is not None and not thumb_pm.isNull():
                    self._current_preview_full_pixmap = thumb_pm
                    self._current_preview_is_thumbnail = True
                    self._current_preview_stage = "thumbnail"
                    self._rescale_active_preview_pixmap()
                else:
                    self._current_preview_full_pixmap = None
                    self._current_preview_is_thumbnail = False
                    self._current_preview_stage = "loading"
                    self.preview_img_lbl.clear()
                    self.preview_img_lbl.setText("Loading full-resolution preview...")

                # 2. Decode the full-resolution image off the GUI thread, then update on Qt GUI thread
                self._start_async_full_preview_load(cid, req_gen)

            kb = entry.file_size_bytes / 1024.0
            badges_str = " • ".join(entry.format_badges) if entry.format_badges else "SDR"
            hdr_line = ""
            if entry.is_hdr_capture:
                hdr_line = (
                    f"\nBadges: [{badges_str}]  •  Peak: {entry.source_peak_nits:.0f} nits  •  "
                    f"Variants: {len(entry.variants)}"
                )
            else:
                hdr_line = f"\nBadges: [{badges_str}]  •  Variants: {len(entry.variants)}"
            self.meta_label.setText(
                f"Date: {entry.date_iso}  •  Dimensions: {entry.width} × {entry.height} px\n"
                f"Size: {kb:.1f} KB  •  Mode: {entry.capture_mode.capitalize()}{hdr_line}"
            )
            if hasattr(self, "btn_hdr_studio"):
                self.btn_hdr_studio.setEnabled(entry.can_reopen_in_hdr_studio)
            if hasattr(self, "btn_cleanup_hdr"):
                self.btn_cleanup_hdr.setEnabled(entry.hdr_source_exists)
            txt = (entry.ocr_text or "").strip()
            self.ocr_preview.setPlainText(txt)
            if txt:
                word_cnt = len(txt.split())
                self.ocr_status_badge.setText(f"{word_cnt} word{'s' if word_cnt != 1 else ''}")
            else:
                self.ocr_status_badge.setText("No text indexed")

        def _show_context_menu(self, pos: QPoint) -> None:
            entry = self._current_entry()
            if entry is None:
                return
            menu = QMenu(self)
            menu.addAction("Open Image", self.open_current_image)
            menu.addAction("Reopen in Editor", self.reopen_current_in_editor)
            menu.addAction("Pin to Screen (or Focus Existing)", self.pin_current_entry)
            menu.addAction("Create Duplicate Pin", self.duplicate_pin_current_entry)
            menu.addSeparator()
            menu.addAction("Copy Image", self.copy_current_image)
            menu.addAction("Copy Recognized Text", self.copy_current_text)
            menu.addAction("Save As...", lambda: self.save_current_as())
            menu.addSeparator()
            fav_label = "Remove from Favorites" if entry.favorite else "Add to Favorites"
            menu.addAction(fav_label, self.toggle_current_favorite)
            menu.addAction("Rename / Set Title...", lambda: self.rename_current_entry())
            menu.addAction("Open File Location", self.open_current_file_location)
            menu.addSeparator()
            if entry.can_reopen_in_hdr_studio:
                menu.addAction("✦ Reopen in HDR Studio", lambda: self.reopen_current_in_hdr_studio())
            menu.addAction("Batch Re-Export Selected...", lambda: self.open_batch_reexport_dialog())
            if entry.hdr_source_exists:
                menu.addAction("Free HDR Source (.exr)...", lambda: self.cleanup_current_hdr_source(confirm=True))
            menu.addSeparator()
            menu.addAction("Delete Selected", lambda: self.delete_selected_items(confirm=True))
            menu.exec(self.grid_list.mapToGlobal(pos))

        def open_current_image(self) -> None:
            entry = self._current_entry()
            if entry is None or entry.resolved_image_path is None:
                return
            p = entry.resolved_image_path
            try:
                if sys.platform == "win32":
                    os.startfile(str(p))  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(["xdg-open", str(p)])
            except Exception:
                pass

        def reopen_current_in_editor(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                QMessageBox.warning(self, "Missing File", "The screenshot file for this history entry could not be found.")
                return False
            self.reopenInEditorRequested.emit(pil_img, entry.display_title)
            return True

        def reopen_current_in_hdr_studio(
            self,
            *,
            preset_store: Optional[Any] = None,
            monitor_manager: Optional[Any] = None,
        ) -> Optional[Any]:
            entry = self._current_entry()
            if entry is None:
                return None
            if not entry.can_reopen_in_hdr_studio:
                QMessageBox.information(
                    self,
                    "HDR Source Not Available",
                    "This History item does not have a retained HDR float source (.exr).\n"
                    "Standard SDR actions (Pin, Copy, Reopen in Editor, Save As) remain available.",
                )
                return None
            studio = self.store.reopen_in_hdr_studio(
                entry.capture_id,
                preset_store=preset_store if preset_store is not None else self._preset_store,
                monitor_manager=monitor_manager if monitor_manager is not None else self._monitor_manager,
                parent=self,
            )

            def _refresh_after_studio(*_args: Any) -> None:
                self._thumb_pixmap_cache.pop(entry.capture_id, None)
                self._preview_pixmap_cache.pop(entry.capture_id, None)
                self.refresh_gallery(preserve_capture_id=entry.capture_id)

            studio.applied_to_capture.connect(_refresh_after_studio)
            studio.export_completed.connect(_refresh_after_studio)
            self.reopenInHdrStudioRequested.emit(entry.capture_id)
            studio.show()
            studio.raise_()
            studio.activateWindow()
            return studio

        def _selected_entries_list(self) -> List[HistoryEntry]:
            sel = self.grid_list.selectedItems()
            if not sel:
                cur = self.grid_list.currentItem()
                if cur is not None:
                    sel = [cur]
            out: List[HistoryEntry] = []
            for it in sel:
                cid = str(it.data(Qt.ItemDataRole.UserRole) or "")
                if cid:
                    ent = self._entry_meta_by_id.get(cid) or self.store.get_entry(cid)
                    if ent is not None:
                        out.append(ent)
            return out

        def open_batch_reexport_dialog(
            self,
            *,
            default_dest_dir: Optional[Path | str] = None,
        ) -> Optional[HistoryBatchReExportDialog]:
            entries = self._selected_entries_list()
            if not entries and self._entries:
                entries = [self._entries[0]]
            if not entries:
                QMessageBox.information(
                    self,
                    "No Captures Selected",
                    "Please select one or more captures in History to batch re-export.",
                )
                return None
            if self._active_batch_reexport_dialog is not None:
                try:
                    self._active_batch_reexport_dialog.close()
                except Exception:
                    pass
            dlg = HistoryBatchReExportDialog(
                self,
                entries,
                preset_store=self._preset_store,
                default_dest_dir=default_dest_dir,
                parent=self,
            )
            self._active_batch_reexport_dialog = dlg
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            return dlg

        def cleanup_current_hdr_source(self, *, confirm: bool = False) -> int:
            entry = self._current_entry()
            if entry is None or not entry.hdr_source_exists:
                return 0
            if confirm:
                hdr_kb = 0.0
                try:
                    hdr_kb = Path(entry.hdr_source_path).stat().st_size / 1024.0
                except Exception:
                    hdr_kb = 0.0
                msg_box = QMessageBox(self)
                msg_box.setIcon(QMessageBox.Icon.Warning)
                msg_box.setWindowTitle("Confirm Permanent HDR Source Removal")
                msg_box.setText(
                    f"Permanently remove the retained HDR (.exr) source file for '{entry.display_title}' "
                    f"({hdr_kb:.1f} KB)?\n\n"
                    "• Reopening this item in HDR Studio and genuine HDR batch re-export will no longer work.\n"
                    "• Your ordinary SDR screenshot card, thumbnail, OCR text, favorites, and any externally saved files will remain intact."
                )
                cancel_btn = msg_box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
                delete_btn = msg_box.addButton("Free HDR Source", QMessageBox.ButtonRole.DestructiveRole)
                msg_box.setDefaultButton(cancel_btn)
                msg_box.setEscapeButton(cancel_btn)
                msg_box.exec()
                if msg_box.clickedButton() is not delete_btn:
                    self._cancelled_hdr_cleanup_count += 1
                    return 0
            self.last_cleanup_error = ""
            try:
                freed = self.store.cleanup_hdr_source(entry.capture_id)
            except Exception as cl_exc:
                self.last_cleanup_error = f"{type(cl_exc).__name__}: {cl_exc}"
                freed = 0
            else:
                if entry.capture_id in getattr(self.store, "pending_cleanup_failures", {}):
                    self.last_cleanup_error = self.store.pending_cleanup_failures[entry.capture_id]
            self.refresh_gallery(preserve_capture_id=entry.capture_id)
            return freed

        def cleanup_all_hdr_sources(self, *, keep_favorites: bool = True) -> Tuple[int, int]:
            cleaned, freed = self.store.cleanup_all_hdr_sources(keep_favorites=keep_favorites)
            self.refresh_gallery()
            return (cleaned, freed)

        def batch_reexport_selected(
            self,
            destination_dir: Path | str,
            *,
            preset_or_params: Optional[Any] = None,
            export_format: str = "sdr_png",
            naming_pattern: str = "{title}_{preset}",
            conflict_policy: str = "rename",
            include_annotations: bool = True,
            allow_ordinary_sdr_copy_fallback: bool = False,
            record_variants_in_history: bool = True,
            progress_callback: Optional[Callable[[int, int, BatchReExportItemResult], None]] = None,
            cancel_event: Optional[threading.Event] = None,
        ) -> BatchReExportSummary:
            sel = self.grid_list.selectedItems()
            if not sel:
                cur = self.grid_list.currentItem()
                if cur is not None:
                    sel = [cur]
            cids = [str(it.data(Qt.ItemDataRole.UserRole)) for it in sel if it.data(Qt.ItemDataRole.UserRole)]
            summary = self.store.batch_reexport_captures(
                cids,
                destination_dir,
                preset_or_params=preset_or_params,
                export_format=export_format,
                naming_pattern=naming_pattern,
                conflict_policy=conflict_policy,
                include_annotations=include_annotations,
                allow_ordinary_sdr_copy_fallback=allow_ordinary_sdr_copy_fallback,
                record_variants_in_history=record_variants_in_history,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
            self.refresh_gallery()
            return summary

        def pin_current_entry(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                QMessageBox.warning(self, "Missing File", "The screenshot file for this history entry could not be found.")
                return False
            self.pinEntryRequested.emit(pil_img, entry.display_title, entry.capture_id)
            self.pinImageRequested.emit(pil_img, entry.display_title)
            return True

        def duplicate_pin_current_entry(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                return False
            self.pinEntryRequested.emit(pil_img, f"{entry.display_title} (Copy)", "")
            self.pinImageRequested.emit(pil_img, f"{entry.display_title} (Copy)")
            return True

        def copy_current_image(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                return False
            cb = QApplication.clipboard()
            if cb is not None:
                pm = self._pil_to_qpixmap(pil_img)
                self._cache_preview_pixmap(entry.capture_id, pm)
                cb.setPixmap(pm)
            self.btn_copy_img.setText("Copied!")
            QTimer.singleShot(1100, lambda: self.btn_copy_img.setText("Copy Image"))
            return True

        def copy_current_text(self) -> str:
            entry = self._current_entry()
            if entry is None:
                return ""
            txt = (entry.ocr_text or "").strip()
            if txt:
                cb = QApplication.clipboard()
                if cb is not None:
                    cb.setText(txt)
                self.btn_copy_txt.setText("Copied!")
                QTimer.singleShot(1100, lambda: self.btn_copy_txt.setText("Copy Text"))
                return txt
            if self._ocr_runner is not None:
                pil_img = self.store.load_full_image_pil(entry.capture_id)
                if pil_img is not None:
                    self.ocr_preview.setPlainText("Recognizing text in background...")
                    self.store.enqueue_async_ocr_indexing(entry.capture_id, pil_img, self._ocr_runner)
                    QTimer.singleShot(250, self._poll_async_history_ocr)
            return ""

        def _poll_async_history_ocr(self) -> None:
            entry = self._current_entry()
            if entry is None:
                return
            if entry.ocr_text:
                self.ocr_preview.setPlainText(entry.ocr_text)
                word_cnt = len(entry.ocr_text.split())
                self.ocr_status_badge.setText(f"{word_cnt} word{'s' if word_cnt != 1 else ''}")
                cb = QApplication.clipboard()
                if cb is not None:
                    cb.setText(entry.ocr_text)
                self.btn_copy_txt.setText("Copied!")
                QTimer.singleShot(1100, lambda: self.btn_copy_txt.setText("Copy Text"))
            elif any(th.is_alive() for th in self.store._bg_ocr_threads):
                QTimer.singleShot(200, self._poll_async_history_ocr)

        def save_current_as(self, dest_path: Optional[Path] = None) -> Optional[Path]:
            entry = self._current_entry()
            if entry is None:
                return None
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                return None
            if dest_path is not None:
                target = Path(dest_path)
            else:
                default_name = entry.display_title
                if not default_name.lower().endswith(".png"):
                    default_name = f"{default_name}.png"
                dest_str, _ = QFileDialog.getSaveFileName(
                    self,
                    "Save Screenshot As",
                    str(Path.home() / "Pictures" / "Prismwake" / default_name),
                    "PNG Image (*.png);;All Files (*.*)",
                )
                if not dest_str:
                    return None
                target = Path(dest_str)
            try:
                _atomic_save_pil_png(pil_img, target)
                return target
            except Exception as exc:
                QMessageBox.warning(self, "Save Error", f"Could not save screenshot:\n{exc}")
                return None

        def toggle_current_favorite(self) -> Optional[bool]:
            entry = self._current_entry()
            if entry is None:
                return None
            new_fav = not entry.favorite
            self.store.set_favorite(entry.capture_id, new_fav)
            self.refresh_gallery(preserve_capture_id=entry.capture_id)
            return new_fav

        def rename_current_entry(self, new_title: Optional[str] = None) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            if new_title is None:
                entered, ok = QInputDialog.getText(
                    self,
                    "Rename Capture",
                    "Enter a title for this screenshot:",
                    text=entry.title or entry.display_title,
                )
                if not ok:
                    return False
                new_title = entered
            ok_upd = self.store.update_title(entry.capture_id, new_title)
            self.refresh_gallery(preserve_capture_id=entry.capture_id)
            return ok_upd

        def open_current_file_location(self) -> Optional[Path]:
            entry = self._current_entry()
            if entry is None or entry.resolved_image_path is None:
                return None
            p = entry.resolved_image_path
            self._last_opened_location = p
            try:
                if sys.platform == "win32":
                    subprocess.Popen(["explorer.exe", f"/select,{p}"])
                else:
                    subprocess.Popen(["xdg-open", str(p.parent)])
            except Exception:
                pass
            return p

        def delete_selected_items(self, *, confirm: bool = True) -> int:
            sel = self.grid_list.selectedItems()
            if not sel:
                cur = self.grid_list.currentItem()
                if cur is not None:
                    sel = [cur]
            if not sel:
                return 0
            ids = [str(it.data(Qt.ItemDataRole.UserRole)) for it in sel if it.data(Qt.ItemDataRole.UserRole)]
            if confirm and len(ids) > 1:
                ans = QMessageBox.question(
                    self,
                    "Confirm Bulk Delete",
                    f"Delete {len(ids)} selected captures from Prismwake History?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return 0
            for cid in ids:
                self._thumb_pixmap_cache.pop(cid, None)
                self._preview_pixmap_cache.pop(cid, None)
            deleted = self.store.delete_entries(ids)
            self.refresh_gallery()
            return deleted

        def prompt_clear_history(self, *, confirm: bool = True, keep_favorites: bool = False) -> int:
            if confirm:
                msg = (
                    "Delete all non-favorite screenshots in History while keeping ★ Favorites?"
                    if keep_favorites
                    else "Are you sure you want to delete all managed screenshots in History?\n"
                    "(Separately saved files in your Pictures folder will not be deleted.)"
                )
                ans = QMessageBox.question(
                    self,
                    "Clear Screenshot History",
                    msg,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return 0
            if not keep_favorites:
                self._thumb_pixmap_cache.clear()
                self._preview_pixmap_cache.clear()
            cleared = self.store.clear_history(keep_favorites=keep_favorites)
            self.refresh_gallery()
            return cleared

else:
    class _HeadlessSize:
        def __init__(self, w: int, h: int) -> None:
            self._w = int(w)
            self._h = int(h)
        def width(self) -> int:
            return self._w
        def height(self) -> int:
            return self._h
        def __eq__(self, other: Any) -> bool:
            if isinstance(other, _HeadlessSize):
                return (self._w, self._h) == (other._w, other._h)
            if isinstance(other, tuple) and len(other) == 2:
                return (self._w, self._h) == (int(other[0]), int(other[1]))
            return False
        def __repr__(self) -> str:
            return f"_HeadlessSize({self._w}, {self._h})"

    class _HeadlessPixmap:
        """Lightweight headless QPixmap representation created strictly on the GUI thread."""
        def __init__(self, width: int, height: int, rgba_bytes: Optional[bytes] = None, *, is_thumbnail: bool = False) -> None:
            self._w = int(width)
            self._h = int(height)
            self._rgba_bytes = rgba_bytes
            self.is_thumbnail = bool(is_thumbnail)
            self.created_thread_id = threading.get_ident()

        def width(self) -> int:
            return self._w

        def height(self) -> int:
            return self._h

        def size(self) -> _HeadlessSize:
            return _HeadlessSize(self._w, self._h)

        def isNull(self) -> bool:
            return self._w <= 0 or self._h <= 0

        @property
        def aspect_ratio(self) -> float:
            return float(self._w) / float(max(1, self._h))

        def scaled(self, target_w: int, target_h: int) -> "_HeadlessPixmap":
            if self.isNull():
                return _HeadlessPixmap(0, 0)
            scale = min(float(max(1, target_w)) / float(self._w), float(max(1, target_h)) / float(self._h))
            dw = max(1, int(round(self._w * scale)))
            dh = max(1, int(round(self._h * scale)))
            return _HeadlessPixmap(dw, dh, None, is_thumbnail=self.is_thumbnail)

    class _HeadlessPreviewLabel:
        def __init__(self, width: int = 420, height: int = 260) -> None:
            self._w = int(width)
            self._h = int(height)
            self._pixmap: Optional[_HeadlessPixmap] = None
            self._text: str = ""

        def size(self) -> _HeadlessSize:
            return _HeadlessSize(self._w, self._h)

        def resize(self, w: int, h: int) -> None:
            self._w = int(w)
            self._h = int(h)

        def pixmap(self) -> Optional[_HeadlessPixmap]:
            return self._pixmap

        def setPixmap(self, pm: _HeadlessPixmap) -> None:
            self._pixmap = pm
            self._text = ""

        def text(self) -> str:
            return self._text

        def setText(self, t: str) -> None:
            self._text = str(t)

        def clear(self) -> None:
            self._pixmap = None
            self._text = ""

    class _HeadlessHistorySignal:
        def __init__(self) -> None:
            self._cbs: List[Callable[..., Any]] = []
        def connect(self, cb: Callable[..., Any]) -> None:
            self._cbs.append(cb)
        def emit(self, *args: Any) -> None:
            for cb in list(self._cbs):
                cb(*args)

    class _HeadlessGelButton:
        def __init__(self, text: str, variant: str = "glass") -> None:
            self._text = str(text)
            self.variant = str(variant)
            self._checked = False
            self._enabled = True
            self.clicked = _HeadlessHistorySignal()
        def text(self) -> str: return self._text
        def setText(self, t: str) -> None: self._text = str(t)
        def isChecked(self) -> bool: return self._checked
        def setChecked(self, c: bool) -> None: self._checked = bool(c)
        def isEnabled(self) -> bool: return self._enabled
        def setEnabled(self, e: bool) -> None: self._enabled = bool(e)
        def click(self) -> None: self.clicked.emit()

    class HistoryCardDelegate:  # type: ignore[no-redef]
        """Headless-compatible HistoryCardDelegate enforcing zero disk/decode I/O inside paint()."""

        ROLE_ENTRY_META = 257
        ROLE_THUMB_PIXMAP = 258

        def __init__(self, history_window: "HistoryWindow", parent: Optional[Any] = None) -> None:
            _ = parent
            self._win = history_window

        def paint(self, painter: Any, option: Any, index: Any) -> Optional[_HeadlessPixmap]:
            _ = (painter, option)
            row_idx = int(getattr(index, "row", lambda: -1)()) if hasattr(index, "row") else int(getattr(index, "row_idx", -1))
            cid = ""
            thumb_pm: Optional[_HeadlessPixmap] = None
            if hasattr(index, "data"):
                cid = str(index.data(256) or "")
                thumb_pm = index.data(self.ROLE_THUMB_PIXMAP)
            elif isinstance(index, dict):
                cid = str(index.get("capture_id", ""))
                thumb_pm = index.get("thumb_pixmap")
            if (thumb_pm is None or thumb_pm.isNull()) and cid:
                thumb_pm = self._win.get_cached_thumbnail_pixmap(cid)
                if thumb_pm is None or thumb_pm.isNull():
                    self._win.request_thumbnail_async(cid, item_row=row_idx, high_priority=True)
            return thumb_pm

    class _HeadlessLineEdit:
        def __init__(self, text: str = "") -> None:
            self._text = str(text)
        def text(self) -> str: return self._text
        def setText(self, t: str) -> None: self._text = str(t)

    class _HeadlessComboBox:
        def __init__(self) -> None:
            self._items: List[Tuple[str, Any, bool]] = []
            self._idx: int = 0
        def clear(self) -> None:
            self._items.clear()
            self._idx = 0
        def addItem(self, label: str, data: Any = None, enabled: bool = True) -> None:
            self._items.append((str(label), data, bool(enabled)))
        def count(self) -> int:
            return len(self._items)
        def itemText(self, i: int) -> str:
            return self._items[i][0]
        def itemData(self, i: int) -> Any:
            return self._items[i][1]
        def currentIndex(self) -> int:
            return self._idx
        def setCurrentIndex(self, i: int) -> None:
            if 0 <= i < len(self._items):
                self._idx = int(i)
        def currentData(self) -> Any:
            return self._items[self._idx][1] if 0 <= self._idx < len(self._items) else None
        def findData(self, data: Any) -> int:
            for i, (_lbl, d, _en) in enumerate(self._items):
                if d == data:
                    return i
            return -1

    class _HeadlessCheckBox:
        def __init__(self, checked: bool = False) -> None:
            self._checked = bool(checked)
        def isChecked(self) -> bool: return self._checked
        def setChecked(self, c: bool) -> None: self._checked = bool(c)

    class _HeadlessProgressBar:
        def __init__(self) -> None:
            self._min = 0
            self._max = 1
            self._val = 0
        def setRange(self, mn: int, mx: int) -> None:
            self._min, self._max = int(mn), int(mx)
        def value(self) -> int: return self._val
        def setValue(self, v: int) -> None: self._val = int(v)
        def maximum(self) -> int: return self._max

    class _HeadlessPlainTextEdit:
        def __init__(self) -> None:
            self._lines: List[str] = []
        def clear(self) -> None: self._lines.clear()
        def appendPlainText(self, line: str) -> None: self._lines.append(str(line))
        def toPlainText(self) -> str: return "\n".join(self._lines)

    class HistoryBatchReExportDialog:  # type: ignore[no-redef]
        """Headless-compatible HistoryBatchReExportDialog executing batch re-export on a background thread."""

        def __init__(
            self,
            history_window: "HistoryWindow",
            selected_entries: Sequence[HistoryEntry],
            *,
            preset_store: Optional[Any] = None,
            default_dest_dir: Optional[Path | str] = None,
            parent: Optional[Any] = None,
        ) -> None:
            _ = parent
            from hdrstudio.presets import HdrPresetStore

            self._history_window = history_window
            self.store = history_window.store
            self.selected_entries: List[HistoryEntry] = list(selected_entries)
            self.selected_capture_ids: List[str] = [e.capture_id for e in self.selected_entries]
            self.hdr_capable_count: int = sum(1 for e in self.selected_entries if e.hdr_source_exists)
            self.sdr_only_count: int = len(self.selected_entries) - self.hdr_capable_count
            self._preset_store = preset_store or HdrPresetStore(self.store.root_dir / "hdr_studio_presets.json")
            self._visible: bool = False
            self._gui_thread_id: int = threading.get_ident()
            self.last_worker_thread_id: Optional[int] = None
            self._worker_thread: Optional[threading.Thread] = None
            self._cancel_event = threading.Event()
            self._running: bool = False
            self._worker_item_delay_sec: float = 0.0
            self.last_summary: Optional[BatchReExportSummary] = None
            self.progress_events: List[Tuple[int, int, str]] = []

            def_dir = Path(default_dest_dir) if default_dest_dir is not None else (self.store.root_dir / "batch_exports")
            self.selection_summary_lbl = _HeadlessPreviewLabel()
            self.selection_summary_lbl.setText(
                f"Selected Captures: {len(self.selected_entries)} | Retained HDR Originals: {self.hdr_capable_count} | SDR-Only: {self.sdr_only_count}"
            )
            self.dest_edit = _HeadlessLineEdit(str(def_dir))
            self.preset_combo = _HeadlessComboBox()
            self.refresh_presets()
            self.format_combo = _HeadlessComboBox()
            self.format_combo.addItem("SDR PNG (.png)", "sdr_png")
            self.format_combo.addItem("SDR JPEG (.jpg)", "sdr_jpg")
            self.format_combo.addItem("HDR OpenEXR (.exr)", "hdr_exr")
            self.format_combo.addItem("Dual SDR PNG + HDR OpenEXR (.png + .exr)", "dual_png_exr")
            self.format_combo.addItem("Windows HDR JPEG XR (.jxr)", "hdr_jxr")
            self.format_combo.addItem("Dual SDR PNG + Windows HDR JPEG XR (.png + .jxr)", "dual_png_jxr")
            self.naming_edit = _HeadlessLineEdit("{title}_{preset}")
            self.conflict_combo = _HeadlessComboBox()
            self.conflict_combo.addItem("Auto-Rename (Keep Existing)", "rename")
            self.conflict_combo.addItem("Skip Existing Files", "skip")
            self.conflict_combo.addItem("Overwrite Existing (Confirm First)", "overwrite")
            self.include_annotations_chk = _HeadlessCheckBox(True)
            self.allow_sdr_fallback_chk = _HeadlessCheckBox(False)
            self.status_lbl = _HeadlessPreviewLabel()
            self.status_lbl.setText("Ready to start batch re-export.")
            self.progress_bar = _HeadlessProgressBar()
            self.progress_bar.setRange(0, max(1, len(self.selected_entries)))
            self.results_text = _HeadlessPlainTextEdit()
            self.start_btn = _HeadlessGelButton("✦ Start Batch Re-Export", "emerald")
            self.start_btn.clicked.connect(lambda: self.start_batch_export())
            self.cancel_job_btn = _HeadlessGelButton("Cancel Job", "ruby")
            self.cancel_job_btn.setEnabled(False)
            self.cancel_job_btn.clicked.connect(self.cancel_active_job)
            self.close_btn = _HeadlessGelButton("Close", "glass")
            self.close_btn.clicked.connect(self.close)

        def refresh_presets(self) -> None:
            self.preset_combo.clear()
            self.preset_combo.addItem("Keep Each Capture's Saved Studio Recipe", "project")
            for pr in self._preset_store.list_all_presets():
                tag = "[Built-in]" if pr.is_builtin else "[User]"
                self.preset_combo.addItem(f"{pr.name} {tag}", pr.preset_id)

        def show(self) -> None: self._visible = True
        def raise_(self) -> None: pass
        def activateWindow(self) -> None: pass
        def isVisible(self) -> bool: return self._visible
        def close(self) -> None:
            if self._running:
                self._cancel_event.set()
                if self._worker_thread is not None and self._worker_thread.is_alive():
                    self._worker_thread.join(timeout=0.25)
            self._visible = False

        @property
        def is_running(self) -> bool:
            return self._running

        def start_batch_export(self, *, confirm_overwrite: Optional[bool] = None) -> bool:
            if self._running or not self.selected_capture_ids:
                return False
            dest_dir = Path(self.dest_edit.text().strip()).expanduser()
            preset_id = str(self.preset_combo.currentData() or "project")
            export_fmt = str(self.format_combo.currentData() or "sdr_png")
            naming_pat = self.naming_edit.text().strip() or "{title}_{preset}"
            conflict_pol = str(self.conflict_combo.currentData() or "rename")
            inc_ann = bool(self.include_annotations_chk.isChecked())
            allow_sdr_fb = bool(self.allow_sdr_fallback_chk.isChecked())

            if conflict_pol == "overwrite":
                colliding = self.store.inspect_batch_reexport_conflicts(
                    self.selected_capture_ids,
                    dest_dir,
                    preset_or_params=preset_id,
                    export_format=export_fmt,
                    naming_pattern=naming_pat,
                    allow_ordinary_sdr_copy_fallback=allow_sdr_fb,
                    preset_store=self._preset_store,
                )
                if colliding and not confirm_overwrite:
                    self.status_lbl.setText("Batch re-export cancelled (existing files were not overwritten).")
                    return False

            self._cancel_event.clear()
            self._running = True
            self.last_summary = None
            self.progress_events.clear()
            self.results_text.clear()
            self.progress_bar.setRange(0, max(1, len(self.selected_capture_ids)))
            self.progress_bar.setValue(0)
            self.start_btn.setEnabled(False)
            self.cancel_job_btn.setEnabled(True)

            cids_snapshot = list(self.selected_capture_ids)
            delay_s = float(self._worker_item_delay_sec)

            def _on_prog(idx: int, tot: int, item_res: BatchReExportItemResult) -> None:
                self.progress_bar.setValue(idx)
                self.progress_events.append((idx, tot, item_res.status))
                self.results_text.appendPlainText(f"[{idx}/{tot}] {item_res.status.upper()}: {item_res.title}")

            def _bg_worker() -> None:
                self.last_worker_thread_id = threading.get_ident()
                summary = self.store.batch_reexport_captures(
                    cids_snapshot,
                    dest_dir,
                    preset_or_params=preset_id,
                    export_format=export_fmt,
                    naming_pattern=naming_pat,
                    conflict_policy=conflict_pol,
                    include_annotations=inc_ann,
                    allow_ordinary_sdr_copy_fallback=allow_sdr_fb,
                    record_variants_in_history=True,
                    preset_store=self._preset_store,
                    per_item_delay_sec=delay_s,
                    progress_callback=_on_prog,
                    cancel_event=self._cancel_event,
                )
                self.last_summary = summary
                self._running = False
                self.start_btn.setEnabled(True)
                self.cancel_job_btn.setEnabled(False)
                self._history_window.refresh_gallery()

            self._worker_thread = threading.Thread(
                target=_bg_worker,
                name="PrismwakeHeadlessBatchReExportWorker",
                daemon=True,
            )
            self._worker_thread.start()
            return True

        def cancel_active_job(self) -> None:
            self._cancel_event.set()

        def wait_for_completion(self, timeout: float = 10.0) -> Optional[BatchReExportSummary]:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                self._worker_thread.join(timeout=max(0.05, float(timeout)))
            return self.last_summary


    class HistoryWindow:  # type: ignore[no-redef]
        """Headless-compatible HistoryWindow controller with genuine async preview & thumbnail workers."""

        INITIAL_VIEWPORT_THUMB_COUNT: int = 16
        THUMB_GUI_DRAIN_BATCH: int = 24
        THUMB_CACHE_CAPACITY: int = 300
        PREVIEW_CACHE_CAPACITY: int = 32

        def __init__(
            self,
            store: ScreenshotHistoryStore,
            *,
            ocr_runner: Optional[Callable[[Image.Image], str]] = None,
            aqua_theme: str = "ocean_current",
            animation_intensity: str = "medium",
            glass_transparency: int = 72,
            safe_mode: bool = False,
            disable_continuous_animations: bool = False,
            preset_store: Optional[Any] = None,
            monitor_manager: Optional[Any] = None,
            parent: Optional[Any] = None,
        ) -> None:
            _ = parent
            self.store = store
            self._ocr_runner = ocr_runner
            self._preset_store = preset_store
            self._monitor_manager = monitor_manager
            self._active_batch_reexport_dialog: Optional[HistoryBatchReExportDialog] = None
            self._cancelled_hdr_cleanup_count: int = 0
            self._next_confirm_hdr_cleanup_choice: Optional[bool] = None
            self._visible = False
            self._current_filter: str = "all"
            self._current_sort: str = "newest"
            self._view_mode: str = "grid"
            self._search_query: str = ""
            self._aqua_theme_display: str = str(aqua_theme or "Bondi Blue")
            self._aqua_theme: str = normalize_history_aqua_theme(aqua_theme)
            self._animation_intensity: str = str(animation_intensity or "medium").strip().lower()
            gt_f = float(glass_transparency)
            self._glass_transparency_float: float = gt_f if gt_f <= 1.0 else (gt_f / 100.0)
            self._glass_transparency: int = max(10, min(95, int(round(gt_f * 100.0)) if gt_f <= 1.0 else int(gt_f)))
            self._safe_mode: bool = bool(safe_mode)
            self._disable_continuous: bool = bool(disable_continuous_animations)
            self.current_entries: List[HistoryEntry] = []
            self._entry_meta_by_id: Dict[str, HistoryEntry] = {}
            self.category_counts: Dict[str, int] = {"all": 0, "favorites": 0, "recent": 0, "recent_7d": 0, "with_text": 0, "with_ocr": 0}
            self.empty_state_kind: str = "empty"
            self.reopenInEditorRequested = _HeadlessHistorySignal()
            self.reopenInHdrStudioRequested = _HeadlessHistorySignal()
            self.pinImageRequested = _HeadlessHistorySignal()
            self.pinEntryRequested = _HeadlessHistorySignal()
            self.openSettingsRequested = _HeadlessHistorySignal()
            self.newCaptureRequested = _HeadlessHistorySignal()
            self._selected_capture_id: Optional[str] = None
            self.selected_capture_ids: List[str] = []
            self._last_opened_location: Optional[Path] = None

            self._gui_thread_id: int = threading.get_ident()
            self._closing: bool = False
            self._async_lock = threading.Lock()
            self._thumb_pixmap_cache: "OrderedDict[str, _HeadlessPixmap]" = OrderedDict()
            self._preview_pixmap_cache: "OrderedDict[str, _HeadlessPixmap]" = OrderedDict()
            self._gallery_load_gen: int = 0
            self._pending_thumb_rows: List[Tuple[int, str, int]] = []
            self._inflight_thumb_cids: set[str] = set()
            self._completed_thumb_decodes: List[Tuple[int, int, str, int, int, Optional[bytes]]] = []
            self._thumb_worker_thread: Optional[threading.Thread] = None
            self._thumb_worker_event = threading.Event()
            self._explicit_visible_range: Optional[Tuple[int, int]] = None

            self.preview_img_lbl = _HeadlessPreviewLabel(420, 260)
            self._current_preview_full_pixmap: Optional[_HeadlessPixmap] = None
            self._current_preview_is_thumbnail: bool = False
            self._current_preview_stage: str = "empty"
            self._current_preview_cid: Optional[str] = None
            self._preview_load_gen: int = 0
            self._pending_preview_request: Optional[Tuple[int, str]] = None
            self._preview_worker_busy: bool = False
            self._completed_preview_decodes: List[Tuple[int, str, int, int, Optional[bytes]]] = []
            self._preview_worker_thread: Optional[threading.Thread] = None
            self._preview_worker_event = threading.Event()
            self._preview_decode_delay_sec: float = 0.0

            self._paint_sync_decode_count: int = 0
            self._bg_thumb_decode_count: int = 0
            self._last_thumb_decode_thread_id: Optional[int] = None
            self._last_thumb_pixmap_thread_id: Optional[int] = None
            self._thumb_decode_order: List[str] = []
            self._bg_preview_decode_count: int = 0
            self._cancelled_preview_decode_count: int = 0
            self._ignored_stale_preview_count: int = 0
            self._last_preview_decode_thread_id: Optional[int] = None
            self._last_preview_gui_update_thread_id: Optional[int] = None

            self.card_delegate = HistoryCardDelegate(self)
            self.settings_btn = _HeadlessGelButton("Storage & Privacy Settings", "glass")
            self.settings_btn.clicked.connect(self.openSettingsRequested.emit)
            self.new_capture_btn = _HeadlessGelButton("✦ New Capture", "emerald")
            self.new_capture_btn.clicked.connect(self.newCaptureRequested.emit)
            self.btn_pin = _HeadlessGelButton("Pin", "sapphire")
            self.btn_edit = _HeadlessGelButton("Reopen in Editor", "emerald")
            self.btn_hdr_studio = _HeadlessGelButton("✦ HDR Studio", "emerald")
            self.btn_hdr_studio.clicked.connect(lambda: self.reopen_current_in_hdr_studio())
            self.btn_cleanup_hdr = _HeadlessGelButton("Free HDR Source", "glass")
            self.btn_cleanup_hdr.clicked.connect(lambda: self.cleanup_current_hdr_source(confirm=True))
            self.btn_batch_reexport = _HeadlessGelButton("Batch Re-Export...", "sapphire")
            self.btn_batch_reexport.clicked.connect(lambda: self.open_batch_reexport_dialog())
            self.btn_copy_img = _HeadlessGelButton("Copy Image", "sapphire")
            self.btn_fav = _HeadlessGelButton("★ Favorite", "glass")
            self.btn_copy_txt = _HeadlessGelButton("Copy Text", "glass")
            self.btn_save_as = _HeadlessGelButton("Save As...", "glass")
            self.btn_rename = _HeadlessGelButton("Rename", "glass")
            self.btn_folder = _HeadlessGelButton("Open Location", "glass")
            self.btn_del = _HeadlessGelButton("Delete", "ruby")
            self.delete_sel_btn = _HeadlessGelButton("Delete Selected", "ruby")
            self.clear_non_fav_btn = _HeadlessGelButton("Clear Non-Favorites", "glass")
            self.clear_btn = _HeadlessGelButton("Clear History...", "ruby")
            self.category_buttons: Dict[str, _HeadlessGelButton] = {
                "all": _HeadlessGelButton("All Captures", "glass"),
                "favorites": _HeadlessGelButton("★ Favorites", "glass"),
                "recent": _HeadlessGelButton("Recent (7 Days)", "glass"),
                "with_text": _HeadlessGelButton("Recognized Text", "glass"),
            }
            self.recovery_status_label = _HeadlessPreviewLabel(220, 28)
            self.recovery_status_label.setText("No pending export receipts")
            self.btn_retry_pending_exports = _HeadlessGelButton("Retry Pending Exports", "sapphire")
            self.btn_retry_pending_exports.clicked.connect(lambda: self.retry_pending_exports())
            self.reconcile_pending_exports_on_open()
            self.refresh_gallery()

        @property
        def selected_capture_id(self) -> Optional[str]:
            return self._selected_capture_id

        @selected_capture_id.setter
        def selected_capture_id(self, cid: Optional[str]) -> None:
            new_cid = str(cid) if cid else None
            self._selected_capture_id = new_cid
            self.selected_capture_ids = [new_cid] if new_cid else []
            self._on_selection_changed()

        @staticmethod
        def _pil_to_rgba_buffer(pil_img: Image.Image) -> Tuple[int, int, bytes]:
            rgba = pil_img.convert("RGBA")
            return rgba.width, rgba.height, rgba.tobytes("raw", "RGBA")

        @staticmethod
        def _rgba_bytes_to_qpixmap(width: int, height: int, rgba_bytes: bytes, *, is_thumbnail: bool = False) -> _HeadlessPixmap:
            return _HeadlessPixmap(width, height, rgba_bytes, is_thumbnail=is_thumbnail)

        @classmethod
        def _pil_to_qpixmap(cls, pil_img: Image.Image, *, is_thumbnail: bool = False) -> _HeadlessPixmap:
            w, h, raw = cls._pil_to_rgba_buffer(pil_img)
            return cls._rgba_bytes_to_qpixmap(w, h, raw, is_thumbnail=is_thumbnail)

        def get_cached_entry_meta(self, capture_id: str) -> Optional[HistoryEntry]:
            return self._entry_meta_by_id.get(capture_id) if capture_id else None

        def get_cached_thumbnail_pixmap(self, capture_id: str) -> Optional[_HeadlessPixmap]:
            if not capture_id:
                return None
            pm = self._thumb_pixmap_cache.get(capture_id)
            if pm is not None:
                self._thumb_pixmap_cache.move_to_end(capture_id)
            return pm

        def _cache_thumb_pixmap(self, capture_id: str, pm: _HeadlessPixmap) -> None:
            self._thumb_pixmap_cache[capture_id] = pm
            self._thumb_pixmap_cache.move_to_end(capture_id)
            while len(self._thumb_pixmap_cache) > self.THUMB_CACHE_CAPACITY:
                self._thumb_pixmap_cache.popitem(last=False)

        def _cache_preview_pixmap(self, capture_id: str, pm: _HeadlessPixmap) -> None:
            self._preview_pixmap_cache[capture_id] = pm
            self._preview_pixmap_cache.move_to_end(capture_id)
            while len(self._preview_pixmap_cache) > self.PREVIEW_CACHE_CAPACITY:
                self._preview_pixmap_cache.popitem(last=False)

        def _load_thumbnail_pixmap_immediate(self, capture_id: str) -> Optional[_HeadlessPixmap]:
            cached = self.get_cached_thumbnail_pixmap(capture_id)
            if cached is not None and not cached.isNull():
                return cached
            thumb_pil = self.store.load_thumbnail_pil(capture_id)
            if thumb_pil is None:
                return None
            pm = self._pil_to_qpixmap(thumb_pil, is_thumbnail=True)
            self._last_thumb_pixmap_thread_id = threading.get_ident()
            self._cache_thumb_pixmap(capture_id, pm)
            return pm

        def ensure_thumbnail_pixmap(self, capture_id: str, *, item_row: int = -1) -> Optional[_HeadlessPixmap]:
            pm = self.get_cached_thumbnail_pixmap(capture_id)
            if pm is not None and not pm.isNull():
                return pm
            self.request_thumbnail_async(capture_id, item_row=item_row, high_priority=True)
            return None

        def set_visible_row_range(self, start_row: int, end_row: int) -> None:
            s = max(0, int(start_row))
            e = max(s, int(end_row))
            self._explicit_visible_range = (s, e)
            self._prioritize_visible_thumbnails()

        def _get_visible_row_range(self) -> Tuple[int, int]:
            total = len(self.current_entries)
            if total <= 0:
                return (0, 0)
            if self._explicit_visible_range is not None:
                s, e = self._explicit_visible_range
                return (max(0, min(total - 1, s)), max(0, min(total - 1, e)))
            return (0, min(total - 1, self.INITIAL_VIEWPORT_THUMB_COUNT - 1))

        def request_thumbnail_async(
            self,
            capture_id: str,
            *,
            item_row: int = -1,
            high_priority: bool = False,
        ) -> None:
            if not capture_id or self._closing or capture_id in self._thumb_pixmap_cache:
                return
            gen = self._gallery_load_gen
            with self._async_lock:
                if capture_id in self._inflight_thumb_cids:
                    return
                for idx, (r_i, c_i, g_i) in enumerate(self._pending_thumb_rows):
                    if c_i == capture_id and g_i == gen:
                        if high_priority and idx > 0:
                            item_tup = self._pending_thumb_rows.pop(idx)
                            self._pending_thumb_rows.insert(0, (item_row if item_row >= 0 else item_tup[0], capture_id, gen))
                        return
                entry_tup = (item_row, capture_id, gen)
                if high_priority:
                    self._pending_thumb_rows.insert(0, entry_tup)
                else:
                    self._pending_thumb_rows.append(entry_tup)
            self._ensure_thumb_worker_running()

        def _prioritize_visible_thumbnails(self) -> None:
            vis_start, vis_end = self._get_visible_row_range()
            with self._async_lock:
                if not self._pending_thumb_rows:
                    return
                vis_bucket: List[Tuple[int, str, int]] = []
                off_bucket: List[Tuple[int, str, int]] = []
                for row_idx, cid, gen in self._pending_thumb_rows:
                    if vis_start <= row_idx <= vis_end:
                        vis_bucket.append((row_idx, cid, gen))
                    else:
                        off_bucket.append((row_idx, cid, gen))
                vis_bucket.sort(key=lambda t: t[0])
                self._pending_thumb_rows = vis_bucket + off_bucket
            self._ensure_thumb_worker_running()

        def _ensure_thumb_worker_running(self) -> None:
            if self._closing:
                return
            if self._thumb_worker_thread is None or not self._thumb_worker_thread.is_alive():
                self._thumb_worker_thread = threading.Thread(
                    target=self._thumb_decode_worker_loop,
                    name="PrismwakeHeadlessThumbWorker",
                    daemon=True,
                )
                self._thumb_worker_thread.start()
            self._thumb_worker_event.set()

        def _thumb_decode_worker_loop(self) -> None:
            while not self._closing:
                item_tup: Optional[Tuple[int, str, int]] = None
                with self._async_lock:
                    if self._pending_thumb_rows:
                        item_tup = self._pending_thumb_rows.pop(0)
                        self._inflight_thumb_cids.add(item_tup[1])
                    else:
                        self._thumb_worker_event.clear()
                if item_tup is None:
                    self._thumb_worker_event.wait(timeout=0.05)
                    with self._async_lock:
                        if not self._pending_thumb_rows:
                            return
                    continue

                row_idx, cid, gen = item_tup
                try:
                    if self._closing or gen != self._gallery_load_gen:
                        continue
                    pil_img = self.store.load_thumbnail_pil(cid)
                    if self._closing or gen != self._gallery_load_gen:
                        continue
                    self._last_thumb_decode_thread_id = threading.get_ident()
                    self._bg_thumb_decode_count += 1
                    self._thumb_decode_order.append(cid)
                    if pil_img is not None:
                        w, h, rgba_bytes = self._pil_to_rgba_buffer(pil_img)
                        with self._async_lock:
                            self._completed_thumb_decodes.append((gen, row_idx, cid, w, h, rgba_bytes))
                finally:
                    with self._async_lock:
                        self._inflight_thumb_cids.discard(cid)

        def _ensure_preview_worker_running(self) -> None:
            if self._closing:
                return
            if self._preview_worker_thread is None or not self._preview_worker_thread.is_alive():
                self._preview_worker_thread = threading.Thread(
                    target=self._preview_decode_worker_loop,
                    name="PrismwakeHeadlessPreviewWorker",
                    daemon=True,
                )
                self._preview_worker_thread.start()
            self._preview_worker_event.set()

        def _start_async_full_preview_load(self, capture_id: str, req_gen: int) -> None:
            if not capture_id or self._closing:
                return
            with self._async_lock:
                if self._pending_preview_request is not None and self._pending_preview_request[0] != req_gen:
                    self._cancelled_preview_decode_count += 1
                self._pending_preview_request = (req_gen, capture_id)
            self._ensure_preview_worker_running()

        def _preview_decode_worker_loop(self) -> None:
            while not self._closing:
                req: Optional[Tuple[int, str]] = None
                with self._async_lock:
                    if self._pending_preview_request is not None:
                        req = self._pending_preview_request
                        self._pending_preview_request = None
                        self._preview_worker_busy = True
                    else:
                        self._preview_worker_busy = False
                        self._preview_worker_event.clear()
                if req is None:
                    self._preview_worker_event.wait(timeout=0.05)
                    with self._async_lock:
                        if self._pending_preview_request is None:
                            self._preview_worker_busy = False
                            return
                    continue

                req_gen, cid = req
                try:
                    if self._closing or req_gen != self._preview_load_gen:
                        with self._async_lock:
                            self._cancelled_preview_decode_count += 1
                        continue

                    delay_rem = float(getattr(self, "_preview_decode_delay_sec", 0.0) or 0.0)
                    while delay_rem > 0.0 and not self._closing:
                        step = min(0.005, delay_rem)
                        time.sleep(step)
                        delay_rem -= step
                        if req_gen != self._preview_load_gen:
                            break

                    if self._closing or req_gen != self._preview_load_gen:
                        with self._async_lock:
                            self._cancelled_preview_decode_count += 1
                        continue

                    self._last_preview_decode_thread_id = threading.get_ident()
                    self._bg_preview_decode_count += 1
                    pil_img = self.store.load_full_image_pil(cid)
                    if self._closing:
                        continue
                    if req_gen != self._preview_load_gen:
                        with self._async_lock:
                            self._cancelled_preview_decode_count += 1
                            if pil_img is not None:
                                w, h, raw = self._pil_to_rgba_buffer(pil_img)
                                self._completed_preview_decodes.append((req_gen, cid, w, h, raw))
                        continue

                    if pil_img is not None:
                        w, h, rgba_bytes = self._pil_to_rgba_buffer(pil_img)
                        with self._async_lock:
                            self._completed_preview_decodes.append((req_gen, cid, w, h, rgba_bytes))
                    else:
                        with self._async_lock:
                            self._completed_preview_decodes.append((req_gen, cid, 0, 0, None))
                finally:
                    with self._async_lock:
                        if self._pending_preview_request is None:
                            self._preview_worker_busy = False

        def _drain_completed_preview_decodes(self) -> None:
            if self._closing or threading.get_ident() != self._gui_thread_id:
                return
            with self._async_lock:
                if not self._completed_preview_decodes:
                    return
                items = list(self._completed_preview_decodes)
                self._completed_preview_decodes.clear()

            for req_gen, cid, w, h, rgba_bytes in items:
                if self._closing or req_gen != self._preview_load_gen or self._selected_capture_id != cid:
                    self._ignored_stale_preview_count += 1
                    continue
                if rgba_bytes is None or w <= 0 or h <= 0:
                    if self._current_preview_full_pixmap is None:
                        self._current_preview_stage = "missing"
                        self.preview_img_lbl.clear()
                        self.preview_img_lbl.setText("Image file missing on disk")
                    continue
                full_pm = self._rgba_bytes_to_qpixmap(w, h, rgba_bytes, is_thumbnail=False)
                self._last_preview_gui_update_thread_id = threading.get_ident()
                self._cache_preview_pixmap(cid, full_pm)
                self._current_preview_full_pixmap = full_pm
                self._current_preview_is_thumbnail = False
                self._current_preview_stage = "full"
                self._current_preview_cid = cid
                self._rescale_active_preview_pixmap()

        def _drain_completed_thumb_decodes(self) -> None:
            if self._closing or threading.get_ident() != self._gui_thread_id:
                return
            with self._async_lock:
                if not self._completed_thumb_decodes:
                    return
                batch = self._completed_thumb_decodes[: self.THUMB_GUI_DRAIN_BATCH]
                self._completed_thumb_decodes = self._completed_thumb_decodes[self.THUMB_GUI_DRAIN_BATCH :]

            for gen, _row_idx, cid, w, h, rgba_bytes in batch:
                if self._closing or gen != self._gallery_load_gen or rgba_bytes is None or w <= 0 or h <= 0:
                    continue
                pm = self._rgba_bytes_to_qpixmap(w, h, rgba_bytes, is_thumbnail=True)
                self._last_thumb_pixmap_thread_id = threading.get_ident()
                self._cache_thumb_pixmap(cid, pm)
                if cid == self._selected_capture_id and self._current_preview_full_pixmap is None:
                    self._current_preview_full_pixmap = pm
                    self._current_preview_is_thumbnail = True
                    self._current_preview_stage = "thumbnail"
                    self._rescale_active_preview_pixmap()

        def _rescale_active_preview_pixmap(self) -> None:
            if self._current_preview_full_pixmap is None or self._current_preview_full_pixmap.isNull():
                return
            lbl_sz = self.preview_img_lbl.size()
            target_w = max(64, lbl_sz.width() - 12)
            target_h = max(64, lbl_sz.height() - 12)
            src_w = max(1, self._current_preview_full_pixmap.width())
            src_h = max(1, self._current_preview_full_pixmap.height())
            if self._current_preview_is_thumbnail:
                eff_w, eff_h = min(target_w, src_w), min(target_h, src_h)
            else:
                eff_w, eff_h = target_w, target_h
            scaled = self._current_preview_full_pixmap.scaled(eff_w, eff_h)
            self.preview_img_lbl.setPixmap(scaled)

        def _on_selection_changed(self) -> None:
            entry = self._current_entry()
            if entry is None:
                with self._async_lock:
                    self._preview_load_gen += 1
                    self._pending_preview_request = None
                self._current_preview_full_pixmap = None
                self._current_preview_is_thumbnail = False
                self._current_preview_stage = "empty"
                self._current_preview_cid = None
                self.preview_img_lbl.clear()
                self.preview_img_lbl.setText("No preview available")
                return

            cid = entry.capture_id
            with self._async_lock:
                self._preview_load_gen += 1
                req_gen = self._preview_load_gen
                if self._pending_preview_request is not None:
                    self._cancelled_preview_decode_count += 1
                    self._pending_preview_request = None
            self._current_preview_cid = cid
            self.btn_fav.setText("★ Unfavorite" if entry.favorite else "★ Favorite")

            if cid in self._preview_pixmap_cache:
                self._preview_pixmap_cache.move_to_end(cid)
                self._current_preview_full_pixmap = self._preview_pixmap_cache[cid]
                self._current_preview_is_thumbnail = False
                self._current_preview_stage = "full"
                self._rescale_active_preview_pixmap()
            elif not entry.image_exists:
                self._current_preview_full_pixmap = None
                self._current_preview_is_thumbnail = False
                self._current_preview_stage = "missing"
                self.preview_img_lbl.clear()
                self.preview_img_lbl.setText("Image file missing on disk")
            else:
                thumb_pm = self._load_thumbnail_pixmap_immediate(cid)
                if thumb_pm is not None and not thumb_pm.isNull():
                    self._current_preview_full_pixmap = thumb_pm
                    self._current_preview_is_thumbnail = True
                    self._current_preview_stage = "thumbnail"
                    self._rescale_active_preview_pixmap()
                else:
                    self._current_preview_full_pixmap = None
                    self._current_preview_is_thumbnail = False
                    self._current_preview_stage = "loading"
                    self.preview_img_lbl.clear()
                    self.preview_img_lbl.setText("Loading full-resolution preview...")
                self._start_async_full_preview_load(cid, req_gen)

        def wait_for_async_preview(self, timeout: float = 2.0) -> bool:
            deadline = time.perf_counter() + max(0.05, float(timeout))
            while time.perf_counter() < deadline:
                self._drain_completed_preview_decodes()
                with self._async_lock:
                    busy = (
                        self._pending_preview_request is not None
                        or self._preview_worker_busy
                        or bool(self._completed_preview_decodes)
                    )
                if not busy and self._current_preview_stage in ("full", "missing", "empty"):
                    return self._current_preview_stage == "full"
                time.sleep(0.005)
            self._drain_completed_preview_decodes()
            return self._current_preview_stage == "full"

        def wait_for_async_thumbnails(self, timeout: float = 2.0) -> int:
            deadline = time.perf_counter() + max(0.05, float(timeout))
            while time.perf_counter() < deadline:
                self._drain_completed_thumb_decodes()
                with self._async_lock:
                    busy = bool(
                        self._pending_thumb_rows
                        or self._inflight_thumb_cids
                        or self._completed_thumb_decodes
                    )
                if not busy:
                    break
                time.sleep(0.005)
            self._drain_completed_thumb_decodes()
            return len(self._thumb_pixmap_cache)

        def apply_aqua_theme_and_config(
            self,
            *,
            aqua_theme: Optional[str] = None,
            animation_intensity: Optional[str] = None,
            glass_transparency: Optional[int] = None,
            safe_mode: Optional[bool] = None,
            disable_continuous_animations: Optional[bool] = None,
        ) -> None:
            if aqua_theme is not None:
                self._aqua_theme_display = str(aqua_theme)
                self._aqua_theme = normalize_history_aqua_theme(aqua_theme)
            if animation_intensity is not None:
                self._animation_intensity = str(animation_intensity).strip().lower()
            if glass_transparency is not None:
                gt_f = float(glass_transparency)
                self._glass_transparency_float = gt_f if gt_f <= 1.0 else (gt_f / 100.0)
                self._glass_transparency = max(10, min(95, int(round(gt_f * 100.0)) if gt_f <= 1.0 else int(gt_f)))
            if safe_mode is not None:
                self._safe_mode = bool(safe_mode)
            if disable_continuous_animations is not None:
                self._disable_continuous = bool(disable_continuous_animations)

        @property
        def aqua_theme(self) -> str:
            return self._aqua_theme_display

        @property
        def animation_intensity(self) -> str:
            return self._animation_intensity

        @property
        def glass_transparency(self) -> float:
            return self._glass_transparency_float

        @property
        def view_mode(self) -> str:
            return self._view_mode

        def clear_search_and_filters(self) -> List[HistoryEntry]:
            self._search_query = ""
            self._current_filter = "all"
            return self.refresh_gallery()

        def clear_non_favorites(self, *, confirm: bool = False) -> int:
            return self.prompt_clear_history(confirm=confirm, keep_favorites=True)

        def request_new_capture(self) -> None:
            self.newCaptureRequested.emit()

        def set_view_mode(self, mode: str) -> str:
            self._view_mode = "list" if str(mode or "grid").strip().lower() == "list" else "grid"
            return self._view_mode

        def _update_recovery_status_widgets(self) -> None:
            pending_cnt = len(self.store.pending_export_receipts)
            unres_tx_cnt = len(self.store.unresolved_project_transactions)
            rep = self.store.last_reconciliation_report
            if pending_cnt > 0:
                rec_note = f" ({rep.reconciled_count} recovered)" if rep.reconciled_count > 0 else ""
                tx_note = (
                    f" • {unres_tx_cnt} unresolved project transaction{'s' if unres_tx_cnt != 1 else ''}"
                    if unres_tx_cnt > 0
                    else ""
                )
                self.recovery_status_label.setText(
                    f"⚠ {pending_cnt} pending export{'s' if pending_cnt != 1 else ''} awaiting commit{rec_note}{tx_note}"
                )
                self.btn_retry_pending_exports.setText(f"Retry Pending Exports ({pending_cnt})")
            elif unres_tx_cnt > 0:
                self.recovery_status_label.setText(
                    f"⚠ {unres_tx_cnt} unresolved project transaction{'s' if unres_tx_cnt != 1 else ''} awaiting recovery"
                )
                self.btn_retry_pending_exports.setText(f"Recover Project State ({unres_tx_cnt})")
            elif rep.reconciled_count > 0 or rep.skipped_deleted_count > 0 or rep.invalid_or_orphaned_count > 0:
                parts: List[str] = []
                if rep.reconciled_count > 0:
                    parts.append(f"Recovered {rep.reconciled_count} pending export{'s' if rep.reconciled_count != 1 else ''}")
                if rep.skipped_deleted_count > 0:
                    parts.append(f"{rep.skipped_deleted_count} deleted skipped")
                if rep.invalid_or_orphaned_count > 0:
                    parts.append(f"{rep.invalid_or_orphaned_count} orphaned cleaned")
                self.recovery_status_label.setText("✓ " + " • ".join(parts))
                self.btn_retry_pending_exports.setText("Retry Pending Exports")
            else:
                self.recovery_status_label.setText("No pending export receipts")
                self.btn_retry_pending_exports.setText("Retry Pending Exports")

        def reconcile_pending_exports_on_open(self, *, force_retry: bool = False) -> PendingExportReconciliationReport:
            self.store.wait_for_startup_reconciliation(timeout=0.35)
            if force_retry or self.store.pending_export_receipts:
                rep = self.store.reconcile_pending_exports_detailed(
                    _from_auto_lifecycle=not force_retry,
                    force_retry=force_retry,
                )
            else:
                rep = self.store.last_reconciliation_report
            self._update_recovery_status_widgets()
            return rep

        def retry_pending_exports(self) -> PendingExportReconciliationReport:
            tx_rec = 0
            if self.store.unresolved_project_transactions or (
                self.store.project_tx_journals_dir.is_dir()
                and any(self.store.project_tx_journals_dir.glob("project_tx_*.json"))
            ):
                tx_rec = self.store.recover_incomplete_project_transactions()
            rep = self.store.reconcile_pending_exports_detailed(
                _from_auto_lifecycle=False,
                force_retry=True,
            )
            self.refresh_gallery()
            if (
                tx_rec > 0
                and len(self.store.pending_export_receipts) == 0
                and len(self.store.unresolved_project_transactions) == 0
                and rep.reconciled_count == 0
            ):
                self.recovery_status_label.setText(
                    f"✓ Recovered {tx_rec} project transaction{'s' if tx_rec != 1 else ''}"
                )
                if hasattr(self.recovery_status_label, "setVisible"):
                    self.recovery_status_label.setVisible(True)
            return rep

        def show(self) -> None:
            self._closing = False
            self._visible = True
            self.refresh_gallery()

        def raise_(self) -> None:
            pass

        def activateWindow(self) -> None:
            pass

        def isVisible(self) -> bool:
            return self._visible

        def close(self) -> None:
            self._closing = True
            self._visible = False
            with self._async_lock:
                self._preview_load_gen += 1
                self._gallery_load_gen += 1
                self._pending_preview_request = None
                self._pending_thumb_rows.clear()
                self._inflight_thumb_cids.clear()
                self._completed_preview_decodes.clear()
                self._completed_thumb_decodes.clear()
            self._preview_worker_event.set()
            self._thumb_worker_event.set()
            for th in (self._preview_worker_thread, self._thumb_worker_thread):
                if th is not None and th.is_alive() and th is not threading.current_thread():
                    th.join(timeout=0.15)

        def set_search_query(self, query: str) -> List[HistoryEntry]:
            self._search_query = str(query or "").strip()
            return self.refresh_gallery()

        def set_filter_mode(self, mode: str) -> List[HistoryEntry]:
            self._current_filter = str(mode or "all").strip().lower()
            for k, btn in self.category_buttons.items():
                btn.setChecked(k == self._current_filter)
            return self.refresh_gallery()

        def set_sort_mode(self, sort_by: str) -> List[HistoryEntry]:
            self._current_sort = str(sort_by or "newest").strip().lower()
            return self.refresh_gallery()

        def refresh_gallery(self, preserve_capture_id: Optional[str] = None) -> List[HistoryEntry]:
            target_cid = preserve_capture_id or self._selected_capture_id
            entries = self.store.search_entries(
                self._search_query,
                filter_mode=self._current_filter,
                sort_by=self._current_sort,
            )
            self._entry_meta_by_id = {e.capture_id: e for e in entries}
            counts = self.store.compute_category_counts()
            self.category_counts = dict(counts)
            self.current_entries = list(entries)
            total_all = counts.get("all", 0)
            if entries:
                self.empty_state_kind = "none"
            elif total_all == 0:
                self.empty_state_kind = "empty"
            else:
                self.empty_state_kind = "no_results"
            for code, btn in self.category_buttons.items():
                btn.setText(f"{code} ({counts.get(code, 0)})")
            self._update_recovery_status_widgets()

            with self._async_lock:
                self._gallery_load_gen += 1
                cur_gen = self._gallery_load_gen
                self._pending_thumb_rows = [
                    (idx, e.capture_id, cur_gen)
                    for idx, e in enumerate(entries)
                    if e.capture_id not in self._thumb_pixmap_cache
                ]
                self._completed_thumb_decodes.clear()

            if entries:
                if target_cid and any(e.capture_id == target_cid for e in entries):
                    self.selected_capture_id = target_cid
                else:
                    self.selected_capture_id = entries[0].capture_id
                self._prioritize_visible_thumbnails()
            else:
                self.selected_capture_id = None
            return entries

        def _current_entry(self) -> Optional[HistoryEntry]:
            if not self._selected_capture_id:
                return None
            return self._entry_meta_by_id.get(self._selected_capture_id) or self.store.get_entry(self._selected_capture_id)

        def reopen_current_in_editor(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                return False
            self.reopenInEditorRequested.emit(pil_img, entry.display_title)
            return True

        def reopen_current_in_hdr_studio(
            self,
            *,
            preset_store: Optional[Any] = None,
            monitor_manager: Optional[Any] = None,
        ) -> Optional[Any]:
            entry = self._current_entry()
            if entry is None or not entry.can_reopen_in_hdr_studio:
                return None
            studio = self.store.reopen_in_hdr_studio(
                entry.capture_id,
                preset_store=preset_store if preset_store is not None else self._preset_store,
                monitor_manager=monitor_manager if monitor_manager is not None else self._monitor_manager,
                parent=None,
            )

            def _refresh_after_studio(*_args: Any) -> None:
                self._thumb_pixmap_cache.pop(entry.capture_id, None)
                self._preview_pixmap_cache.pop(entry.capture_id, None)
                self.refresh_gallery(preserve_capture_id=entry.capture_id)

            studio.applied_to_capture.connect(_refresh_after_studio)
            studio.export_completed.connect(_refresh_after_studio)
            self.reopenInHdrStudioRequested.emit(entry.capture_id)
            return studio

        def _selected_entries_list(self) -> List[HistoryEntry]:
            targets = list(self.selected_capture_ids) if self.selected_capture_ids else (
                [self._selected_capture_id] if self._selected_capture_id else []
            )
            out: List[HistoryEntry] = []
            for cid in targets:
                if cid:
                    ent = self._entry_meta_by_id.get(cid) or self.store.get_entry(cid)
                    if ent is not None:
                        out.append(ent)
            return out

        def open_batch_reexport_dialog(
            self,
            *,
            default_dest_dir: Optional[Path | str] = None,
        ) -> Optional[HistoryBatchReExportDialog]:
            entries = self._selected_entries_list()
            if not entries and self.current_entries:
                entries = [self.current_entries[0]]
            if not entries:
                return None
            dlg = HistoryBatchReExportDialog(
                self,
                entries,
                preset_store=self._preset_store,
                default_dest_dir=default_dest_dir,
            )
            self._active_batch_reexport_dialog = dlg
            dlg.show()
            return dlg

        def cleanup_current_hdr_source(self, *, confirm: bool = False) -> int:
            entry = self._current_entry()
            if entry is None or not entry.hdr_source_exists:
                return 0
            if confirm:
                # Default to Cancel (False) unless explicitly approved via _next_confirm_hdr_cleanup_choice=True
                choice = self._next_confirm_hdr_cleanup_choice
                self._next_confirm_hdr_cleanup_choice = None
                if not choice:
                    self._cancelled_hdr_cleanup_count += 1
                    return 0
            self.last_cleanup_error = ""
            try:
                freed = self.store.cleanup_hdr_source(entry.capture_id)
            except Exception as cl_exc:
                self.last_cleanup_error = f"{type(cl_exc).__name__}: {cl_exc}"
                freed = 0
            else:
                if entry.capture_id in getattr(self.store, "pending_cleanup_failures", {}):
                    self.last_cleanup_error = self.store.pending_cleanup_failures[entry.capture_id]
            self.refresh_gallery(preserve_capture_id=entry.capture_id)
            return freed

        def cleanup_all_hdr_sources(self, *, keep_favorites: bool = True) -> Tuple[int, int]:
            cleaned, freed = self.store.cleanup_all_hdr_sources(keep_favorites=keep_favorites)
            self.refresh_gallery()
            return (cleaned, freed)

        def batch_reexport_selected(
            self,
            destination_dir: Path | str,
            *,
            preset_or_params: Optional[Any] = None,
            export_format: str = "sdr_png",
            naming_pattern: str = "{title}_{preset}",
            conflict_policy: str = "rename",
            include_annotations: bool = True,
            allow_ordinary_sdr_copy_fallback: bool = False,
            record_variants_in_history: bool = True,
            progress_callback: Optional[Callable[[int, int, BatchReExportItemResult], None]] = None,
            cancel_event: Optional[threading.Event] = None,
        ) -> BatchReExportSummary:
            targets = list(self.selected_capture_ids) if self.selected_capture_ids else (
                [self._selected_capture_id] if self._selected_capture_id else []
            )
            summary = self.store.batch_reexport_captures(
                targets,
                destination_dir,
                preset_or_params=preset_or_params,
                export_format=export_format,
                naming_pattern=naming_pattern,
                conflict_policy=conflict_policy,
                include_annotations=include_annotations,
                allow_ordinary_sdr_copy_fallback=allow_ordinary_sdr_copy_fallback,
                record_variants_in_history=record_variants_in_history,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
            self.refresh_gallery()
            return summary

        def pin_current_entry(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                return False
            self.pinEntryRequested.emit(pil_img, entry.display_title, entry.capture_id)
            self.pinImageRequested.emit(pil_img, entry.display_title)
            return True

        def duplicate_pin_current_entry(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                return False
            self.pinEntryRequested.emit(pil_img, f"{entry.display_title} (Copy)", "")
            self.pinImageRequested.emit(pil_img, f"{entry.display_title} (Copy)")
            return True

        def copy_current_image(self) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            return self.store.load_full_image_pil(entry.capture_id) is not None

        def copy_current_text(self) -> str:
            entry = self._current_entry()
            if entry is None:
                return ""
            if entry.ocr_text.strip():
                return entry.ocr_text.strip()
            if self._ocr_runner is not None:
                pil_img = self.store.load_full_image_pil(entry.capture_id)
                if pil_img is not None:
                    txt = (self._ocr_runner(pil_img) or "").strip()
                    if txt:
                        self.store.update_ocr_text(entry.capture_id, txt)
                    return txt
            return ""

        def save_current_as(self, dest_path: Path) -> Optional[Path]:
            entry = self._current_entry()
            if entry is None:
                return None
            pil_img = self.store.load_full_image_pil(entry.capture_id)
            if pil_img is None:
                return None
            target = Path(dest_path)
            _atomic_save_pil_png(pil_img, target)
            return target

        def toggle_current_favorite(self) -> Optional[bool]:
            entry = self._current_entry()
            if entry is None:
                return None
            new_fav = not entry.favorite
            self.store.set_favorite(entry.capture_id, new_fav)
            self.refresh_gallery(preserve_capture_id=entry.capture_id)
            return new_fav

        def rename_current_entry(self, new_title: str) -> bool:
            entry = self._current_entry()
            if entry is None:
                return False
            ok = self.store.update_title(entry.capture_id, new_title)
            self.refresh_gallery(preserve_capture_id=entry.capture_id)
            return ok

        def open_current_file_location(self) -> Optional[Path]:
            entry = self._current_entry()
            if entry is None or entry.resolved_image_path is None:
                return None
            self._last_opened_location = entry.resolved_image_path
            return entry.resolved_image_path

        def delete_selected_items(self, *, confirm: bool = False) -> int:
            _ = confirm
            targets = list(self.selected_capture_ids) if self.selected_capture_ids else (
                [self._selected_capture_id] if self._selected_capture_id else []
            )
            if not targets:
                return 0
            for cid in targets:
                self._thumb_pixmap_cache.pop(cid, None)
                self._preview_pixmap_cache.pop(cid, None)
            deleted = self.store.delete_entries(targets)
            self.selected_capture_ids.clear()
            self.refresh_gallery()
            return deleted

        def prompt_clear_history(self, *, confirm: bool = False, keep_favorites: bool = False) -> int:
            _ = confirm
            if not keep_favorites:
                self._thumb_pixmap_cache.clear()
                self._preview_pixmap_cache.clear()
            cleared = self.store.clear_history(keep_favorites=keep_favorites)
            self.refresh_gallery()
            return cleared