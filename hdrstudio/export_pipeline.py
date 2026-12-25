"""
Prismwake v0.3.0 (`HDR Studio`) — Single & Dual Export Pipeline (`hdrstudio.export_pipeline`)
=============================================================================================
Implements the unified SDR PNG / HDR OpenEXR (`.exr`) / HDR JPEG XR (`.jxr`) / Paired Dual Export
pipeline:
  - Output modes (`VALID_EXPORT_FORMATS`):
      * `"sdr_png"`      : SDR PNG only (v0.2.0 default behavior preserved).
      * `"hdr_exr"`      : Genuine HDR OpenEXR (`.exr`) only.
      * `"dual_png_exr"` : Simultaneous paired HDR OpenEXR (`.exr`) + SDR PNG (`.png`)
                           using a shared collision-free basename and shared `capture_id`.
      * `"hdr_jxr"`      : Genuine Windows WIC HDR JPEG XR (`.jxr`) only.
      * `"dual_png_jxr"` : Simultaneous paired HDR JPEG XR (`.jxr`) + SDR PNG (`.png`)
                           using a shared collision-free basename and shared `capture_id`.
  - Strict SDR Guardrails:
      * Attempting `"hdr_exr"`, `"dual_png_exr"`, `"hdr_jxr"`, or `"dual_png_jxr"` when the
        capture has no genuine HDR source (`not doc.can_export_genuine_hdr`) raises
        `SdrSourceCannotExportHdrError` with an actionable user-facing explanation—never
        fabricating HDR from 8-bit SDR pixels.
  - Strict Overwrite Safety Contract (P0 Fix):
      * `execute_hdr_studio_export` defaults to `allow_overwrite=False` and `conflict_policy="fail"`.
      * When `explicit_base_path` is provided, all target output paths (`stem.png` and `stem.exr`/`.jxr`
        for dual export, or single `.exr`/`.jxr`/`.png`) are checked before writing.
      * Never blindly overwrites companion paths that were not explicitly listed in
        `overwrite_approved_paths`.
      * Stages writes to pre-existing approved files via sibling `.staged` files and commits them
        only after all requested formats pass verification, so a second-format failure never
        destroys or corrupts a pre-existing file on disk.
  - Linear-scRGB HDR Annotation Compositing:
      * `prepare_export_scrgb_pixels` composites any `hdr_doc.annotations_snapshot` (and explicit
        `redaction_boxes_crop`) directly in linear-scRGB float space (`composite_annotations_linear_scrgb`)
        using `hdr_doc.annotation_reference_white_nits` so exported `.exr` and `.jxr` files preserve
        exact untouched HDR background floats while rendering crisp calibrated annotations.
"""

from __future__ import annotations

import copy

import json
import math

from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import os
import secrets
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np
from PIL import Image

from .color_science import (
    DEFAULT_SDR_WHITE_SCALE,
    SCRGB_COLOR_SPACE_ID,
    SCRGB_NOMINAL_UNIT_NITS,
    HdrValidationError,
    SdrSourceCannotExportHdrError,
    apply_permanent_redaction_scrgb,
    tone_map_scrgb_to_srgb,
)
from .document import (
    ExportVariantRecord,
    HdrCaptureDocument,
    ToneMapParameters,
)
from .exr_io import (
    OpenExrDecodedImage,
    read_openexr_file,
    write_openexr_atomic,
)
from .hdr_compositor import (
    composite_annotations_linear_scrgb,
)
from .jxr_wic import (
    JxrDecodedImage,
    WicJxrBackendProtocol,
    write_jxr_atomic,
)


VALID_EXPORT_FORMATS: Tuple[str, ...] = (
    "sdr_png",
    "hdr_exr",
    "dual_png_exr",
    "hdr_jxr",
    "dual_png_jxr",
)

HDR_CAPABLE_EXPORT_FORMATS: Tuple[str, ...] = (
    "hdr_exr",
    "dual_png_exr",
    "hdr_jxr",
    "dual_png_jxr",
)

DUAL_EXPORT_FORMATS: Tuple[str, ...] = (
    "dual_png_exr",
    "dual_png_jxr",
)

VALID_CONFLICT_POLICIES: Tuple[str, ...] = (
    "fail",
    "auto_rename",
    "overwrite_approved",
    "prompt",
)


class ExportLifecycleState:
    """
    Explicit, thread-safe state machine states for single and multi-file HDR/SDR exports:
      - INITIALIZING          : Snapshot created; worker not yet encoding.
      - ENCODING_TEMP         : Worker encoding and verifying temporary/staged output files (cancellable).
      - COMMITTING_FILES      : Atomic replacement of destination files with rollback protection.
      - FILES_COMMITTED       : Commit boundary crossed; output files are final on disk (non-cancellable).
      - PERSISTING_HISTORY    : Write-ahead receipt recorded; SQLite/manifest History transaction running.
      - COMPLETED             : Both output files AND History registration succeeded; receipt cleaned up.
      - HISTORY_PENDING_RETRY : Output files are committed on disk, but History persistence failed and left a durable retry receipt.
      - CANCELLED_PRE_COMMIT  : Cancelled before or during file commit; all temp/staged files cleaned and pre-existing files restored.
      - FAILED                : Non-cancellation error before file commit completed.
    """
    INITIALIZING: str = "INITIALIZING"
    ENCODING_TEMP: str = "ENCODING_TEMP"
    COMMITTING_FILES: str = "COMMITTING_FILES"
    FILES_COMMITTED: str = "FILES_COMMITTED"
    COMMITTED_SYNC_UNCERTAIN: str = "COMMITTED_SYNC_UNCERTAIN"
    PERSISTING_HISTORY: str = "PERSISTING_HISTORY"
    COMPLETED: str = "COMPLETED"
    HISTORY_PENDING_RETRY: str = "HISTORY_PENDING_RETRY"
    CANCELLED_PRE_COMMIT: str = "CANCELLED_PRE_COMMIT"
    FAILED: str = "FAILED"

    CANCELLABLE_STATES: Tuple[str, ...] = (
        INITIALIZING,
        ENCODING_TEMP,
        COMMITTING_FILES,
    )
    POST_COMMIT_STATES: Tuple[str, ...] = (
        FILES_COMMITTED,
        COMMITTED_SYNC_UNCERTAIN,
        PERSISTING_HISTORY,
        COMPLETED,
        HISTORY_PENDING_RETRY,
    )


class DestinationOwnershipState:
    """Explicit per-destination ownership states for transactional export recovery."""
    RESERVED: str = "reserved"
    UNTOUCHED: str = "untouched"
    CHANGED_BY_OTHER_WRITER: str = "changed_by_other_writer"
    PUBLISHED_BY_THIS_OP: str = "published_by_this_op"
    RESTORED: str = "restored"
    COMMITTED: str = "committed"

EXPORT_FORMAT_LABELS: Dict[str, str] = {
    "sdr_png": "SDR PNG (.png)",
    "hdr_exr": "HDR OpenEXR (.exr)",
    "dual_png_exr": "Dual HDR EXR + SDR PNG (.exr + .png)",
    "hdr_jxr": "HDR JPEG XR (.jxr)",
    "dual_png_jxr": "Dual HDR JXR + SDR PNG (.jxr + .png)",
}

EXPORT_FORMAT_SHORT_BADGES: Dict[str, str] = {
    "sdr_png": "Out: PNG (SDR)",
    "hdr_exr": "Out: EXR (HDR)",
    "dual_png_exr": "Out: PNG+EXR",
    "hdr_jxr": "Out: JXR (HDR)",
    "dual_png_jxr": "Out: PNG+JXR",
}

SDR_ONLY_HDR_DISABLED_REASON: str = (
    "Genuine HDR export (.exr / .jxr) is unavailable because this capture comes from an 8-bit SDR "
    "surface. Prismwake never fabricates fake HDR files from 8-bit SDR screenshots."
)

_EXPORT_RESERVATION_LOCK = threading.Lock()
_RESERVED_EXPORT_STEMS: set = set()
_PNG_TMP_SEQ: int = 0
_KNOWN_EXPORT_SUFFIXES: Tuple[str, ...] = (".png", ".exr", ".jxr", ".wdp", ".hdp", ".jpg", ".jpeg", ".bmp")


class UnapprovedOverwriteError(FileExistsError):
    """
    Raised when an export targets one or more existing files on disk without explicit
    per-file overwrite approval (`overwrite_approved_paths`) or `conflict_policy='auto_rename'`.
    """

    def __init__(self, message: str, existing_paths: Sequence[Path] = ()) -> None:
        super().__init__(message)
        self.existing_paths: Tuple[Path, ...] = tuple(existing_paths)


class ExportDestinationOwnershipConflictError(OSError):
    """Raised when a destination file's live bytes no longer match this export's
    verified staged content, preventing destructive rollback restore or unlink."""


def _normalize_path_key(p: Path | str) -> str:
    """Returns a case-normalized resolved string key for cross-platform path comparisons."""
    try:
        resolved = Path(p).expanduser().resolve()
    except OSError:
        resolved = Path(p).expanduser()
    return os.path.normcase(str(resolved))


def normalize_export_format(fmt: Optional[str]) -> str:
    """Normalizes an export format identifier into one of `VALID_EXPORT_FORMATS`."""
    raw = str(fmt or "sdr_png").strip().lower()
    aliases = {
        "png": "sdr_png",
        "sdr": "sdr_png",
        "sdr_png": "sdr_png",
        "exr": "hdr_exr",
        "hdr": "hdr_exr",
        "hdr_exr": "hdr_exr",
        "openexr": "hdr_exr",
        "both": "dual_png_exr",
        "dual": "dual_png_exr",
        "dual_png_exr": "dual_png_exr",
        "png+exr": "dual_png_exr",
        "exr+png": "dual_png_exr",
        "jxr": "hdr_jxr",
        "hdr_jxr": "hdr_jxr",
        "jpegxr": "hdr_jxr",
        "jpeg_xr": "hdr_jxr",
        "wdp": "hdr_jxr",
        "dual_png_jxr": "dual_png_jxr",
        "png+jxr": "dual_png_jxr",
        "jxr+png": "dual_png_jxr",
    }
    return aliases.get(raw, "sdr_png")


def _extract_stem_and_extensions_for_explicit_path(
    explicit_base_path: Path | str,
    export_format: str,
) -> Tuple[Path, str, Tuple[str, ...]]:
    """
    Extracts `(parent_dir, clean_stem, required_extensions)` for a user-supplied Save As path.
    """
    norm_fmt = normalize_export_format(export_format)
    base_p = Path(explicit_base_path).expanduser()
    parent_dir = base_p.parent
    raw_suffix = base_p.suffix.lower()
    if raw_suffix in _KNOWN_EXPORT_SUFFIXES and base_p.stem:
        stem = base_p.stem
    else:
        stem = base_p.name

    if norm_fmt == "dual_png_exr":
        req_exts: Tuple[str, ...] = (".png", ".exr")
    elif norm_fmt == "dual_png_jxr":
        req_exts = (".png", ".jxr")
    elif norm_fmt == "hdr_exr":
        req_exts = (".exr",)
    elif norm_fmt == "hdr_jxr":
        req_exts = (".jxr",)
    else:
        sdr_ext = raw_suffix if raw_suffix in (".png", ".jpg", ".jpeg", ".bmp") else ".png"
        req_exts = (sdr_ext,)
    return parent_dir, stem, req_exts


@dataclass(frozen=True)
class ExportPathConflictReport:
    """
    Detailed pre-flight conflict inspection for explicit Save As / Dual Export paths.
    """
    export_format: str
    target_dir: Path
    requested_stem: str
    requested_paths: Dict[str, Path]
    existing_paths: Tuple[Path, ...]
    suggested_stem: str
    suggested_paths: Dict[str, Path]
    existing_file_identities: Dict[str, Tuple[str, int]] = field(default_factory=dict)

    @property
    def has_conflicts(self) -> bool:
        return len(self.existing_paths) > 0


def inspect_export_path_conflicts(
    explicit_base_path: Path | str,
    export_format: str,
) -> ExportPathConflictReport:
    """
    Inspects all target output paths that would be written for `explicit_base_path` under
    `export_format` (`stem.png` and `stem.exr`/`.jxr` for dual export, `stem.exr`/`.jxr` for HDR
    export, or `stem.png`/`.jpg` for SDR export).
    Returns an `ExportPathConflictReport` listing every target path that already exists on disk
    as well as the next collision-free shared basename (`<stem>_1`, `<stem>_2`, ...).
    """
    norm_fmt = normalize_export_format(export_format)
    parent_dir, stem, req_exts = _extract_stem_and_extensions_for_explicit_path(
        explicit_base_path, norm_fmt
    )
    requested_paths: Dict[str, Path] = {
        ext: parent_dir / f"{stem}{ext}" for ext in req_exts
    }
    existing_list: List[Path] = [
        p for p in requested_paths.values() if p.exists()
    ]
    existing_identities: Dict[str, Tuple[str, int]] = {}
    for _ep in existing_list:
        _eid = _hash_file_sha256_and_size(_ep)
        if _eid is not None:
            existing_identities[_normalize_path_key(_ep)] = _eid

    with _EXPORT_RESERVATION_LOCK:
        if not existing_list and _normalize_path_key(parent_dir / stem) not in _RESERVED_EXPORT_STEMS:
            suggested_stem = stem
            suggested_paths = dict(requested_paths)
        else:
            counter = 1
            while True:
                cand_stem = f"{stem}_{counter}"
                cand_key = _normalize_path_key(parent_dir / cand_stem)
                cand_map = {ext: parent_dir / f"{cand_stem}{ext}" for ext in req_exts}
                if cand_key not in _RESERVED_EXPORT_STEMS and not any(
                    cp.exists() for cp in cand_map.values()
                ):
                    suggested_stem = cand_stem
                    suggested_paths = cand_map
                    break
                counter += 1

    return ExportPathConflictReport(
        export_format=norm_fmt,
        target_dir=parent_dir,
        requested_stem=stem,
        requested_paths=requested_paths,
        existing_paths=tuple(existing_list),
        suggested_stem=suggested_stem,
        suggested_paths=suggested_paths,
        existing_file_identities=existing_identities,
    )


@dataclass
class DualExportResult:
    """
    Structured outcome of a single or paired SDR/HDR export operation.
    Never reports `ok=True` when a requested file failed to write or verify.
    """
    ok: bool
    export_format: str                # "sdr_png", "hdr_exr", "dual_png_exr", "hdr_jxr", "dual_png_jxr"
    capture_id: str
    shared_basename: str
    sdr_png_path: Optional[Path] = None
    hdr_exr_path: Optional[Path] = None
    hdr_jxr_path: Optional[Path] = None
    decoded_exr: Optional[OpenExrDecodedImage] = None
    decoded_jxr: Optional[JxrDecodedImage] = None
    variants: List[ExportVariantRecord] = field(default_factory=list)
    partial_failure: bool = False
    rollback_succeeded: bool = False
    cancelled: bool = False
    error_message: str = ""
    failed_stage: str = ""
    frozen_annotations_snapshot: List[Dict[str, Any]] = field(default_factory=list)
    frozen_tone_map_params: Optional[ToneMapParameters] = None
    frozen_annotation_white_nits: float = 203.0
    studio_edit_revision: int = 0
    files_committed: bool = False
    late_cancel_ignored: bool = False
    history_persisted: bool = False
    history_persistence_error: str = ""
    history_retry_pending: bool = False
    history_attempts: int = 0
    export_transaction_id: str = ""
    lifecycle_state: str = ExportLifecycleState.INITIALIZING
    affected_destinations: List[Path] = field(default_factory=list)
    rollback_failed_destinations: List[Path] = field(default_factory=list)
    retained_rollback_backups: Dict[str, Path] = field(default_factory=dict)
    rollback_recovery_record_path: Optional[Path] = None
    pending_cleanup_record_path: Optional[Path] = None
    remaining_cleanup_files: List[Path] = field(default_factory=list)
    commit_durability_uncertain: bool = False
    durability_sync_verified: bool = True
    durability_sync_error: str = ""
    destination_ownership: Dict[str, str] = field(default_factory=dict)
    skipped_user_modified_destinations: List[Path] = field(default_factory=list)

    @property
    def is_fully_completed(self) -> bool:
        """Returns True only when output files are committed AND History persistence succeeded."""
        return bool(
            self.ok
            and self.files_committed
            and not self.cancelled
            and self.history_persisted
            and not self.history_retry_pending
            and self.lifecycle_state == ExportLifecycleState.COMPLETED
        )

    @property
    def primary_path(self) -> Optional[Path]:
        """Returns the primary file path (prefers SDR PNG in dual mode for History/Explorer preview)."""
        return self.sdr_png_path or self.hdr_exr_path or self.hdr_jxr_path

    @property
    def hdr_path(self) -> Optional[Path]:
        """Returns the exported HDR file path (`.exr` or `.jxr`) when present."""
        return self.hdr_exr_path or self.hdr_jxr_path

    @property
    def saved_paths(self) -> List[Path]:
        out: List[Path] = []
        if self.sdr_png_path is not None:
            out.append(self.sdr_png_path)
        if self.hdr_exr_path is not None:
            out.append(self.hdr_exr_path)
        if self.hdr_jxr_path is not None:
            out.append(self.hdr_jxr_path)
        return out


def _sha256_and_size(path: Path) -> Tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest().lower(), total


_UNSUPPORTED_FSYNC_ERRNOS: Set[int] = {
    errno.EINVAL,
    errno.EBADF,
    errno.EROFS,
    errno.EPERM,
    errno.EACCES,
    errno.ENOSYS,
}
for _eno_name in ("ENOTSUP", "EOPNOTSUPP"):
    _eno_val = getattr(errno, _eno_name, None)
    if isinstance(_eno_val, int):
        _UNSUPPORTED_FSYNC_ERRNOS.add(_eno_val)


def _fsync_dir_checked(dir_path: Path) -> Tuple[bool, Optional[str]]:
    """
    Flushes directory metadata for `dir_path`, separating unsupported platform/filesystem
    primitives from real I/O durability failures (`EIO`, `ENOSPC`, `EDQUOT`, etc.):
      - Returns `(True, None)` when POSIX directory `os.fsync` succeeds.
      - Returns `(False, <reason>)` when the platform (e.g., Windows) or filesystem does not
        support POSIX directory `fsync`.
      - Raises `OSError` on real I/O failures so callers never hide durability errors.
    """
    if os.name == "nt":
        return False, "windows_dir_fsync_unsupported"
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
    except OSError as exc:
        if exc.errno in _UNSUPPORTED_FSYNC_ERRNOS:
            return False, f"dir_open_unsupported:{exc.errno}"
        raise
    try:
        os.fsync(dfd)
        return True, None
    except OSError as exc:
        if exc.errno in _UNSUPPORTED_FSYNC_ERRNOS:
            return False, f"dir_fsync_unsupported:{exc.errno}"
        raise
    finally:
        try:
            os.close(dfd)
        except OSError:
            pass


def _fsync_dir_best_effort(dir_path: Path) -> None:
    """Best-effort directory sync for non-critical cleanup paths; re-raises nothing."""
    try:
        _fsync_dir_checked(dir_path)
    except OSError:
        pass


def _write_bytes_exclusive_verified(dest_path: Path, payload: bytes) -> Tuple[str, int]:
    exp_sha = hashlib.sha256(payload).hexdigest().lower()
    exp_size = len(payload)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(dest_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError as fs_exc:
                if fs_exc.errno not in _UNSUPPORTED_FSYNC_ERRNOS:
                    raise
    except BaseException:
        try:
            dest_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _fsync_dir_checked(dest_path.parent)
    got_sha, got_size = _sha256_and_size(dest_path)
    if got_sha != exp_sha or got_size != exp_size:
        try:
            dest_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise OSError(f"Exclusive write verification failed for '{dest_path}'.")
    return got_sha, got_size


def _stat_identity(path: Path) -> Optional[Tuple[int, int, int, int]]:
    """Returns `(st_dev, st_ino, st_size, st_mtime_ns)` via `lstat`, or `None` if absent."""
    try:
        st = os.lstat(path)
        return (int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return None


def _hash_and_stat_file(path: Path) -> Optional[Tuple[str, int, Tuple[int, int, int, int]]]:
    """Reads `path` and returns `(sha256_hex, size, stat_id)` only when `lstat` is stable across the read."""
    try:
        for _ in range(2):
            st1 = _stat_identity(path)
            if st1 is None or not path.is_file():
                return None
            data = path.read_bytes()
            st2 = _stat_identity(path)
            if st2 == st1:
                return (hashlib.sha256(data).hexdigest().lower(), len(data), st2)
        return None
    except OSError:
        return None


def _safe_unlink_owned_export_output(
    final_path: Path,
    *,
    authorized_identities: Sequence[Tuple[str, int]],
    expected_stub_dev_ino: Optional[Tuple[int, int]] = None,
) -> bool:
    """
    Unlinks `final_path` ONLY after verifying ownership:
      - For non-empty staged content: live `(sha256, size)` matches a non-empty entry in
        `authorized_identities`.
      - For a 0-byte file (`(_EMPTY_FILE_SHA256, 0)`): NEVER authorized by size 0 alone;
        REQUIRES `expected_stub_dev_ino` to match live `(st_dev, st_ino)` so another writer's
        newly opened empty file is never unlinked.
    Re-checks `lstat` immediately before `unlink` to narrow TOCTOU; raises
    `ExportDestinationOwnershipConflictError` if ownership is uncertain or changed by another writer.

    Platform limitation: neither POSIX `unlink()` nor standard Win32 `DeleteFileW()` provides
    kernel-atomic compare-and-unlink on file content/inode; re-checking `(st_dev, st_ino, st_size, st_mtime_ns)`
    immediately prior to `unlink` minimizes the race window to the final syscall boundary.
    """
    if final_path.is_symlink():
        raise ExportDestinationOwnershipConflictError(
            f"Refusing to unlink '{final_path}': destination is a symlink."
        )
    if not final_path.exists():
        return True
    auth_non_empty = {
        (str(s).strip().lower(), int(sz))
        for s, sz in authorized_identities
        if str(s or "").strip() and int(sz) > 0
    }
    if not auth_non_empty and expected_stub_dev_ino is None:
        raise ExportDestinationOwnershipConflictError(
            f"Refusing to unlink '{final_path}': missing verified ownership evidence."
        )

    def _matches_ownership(sha_val: str, sz_val: int, st_val: Tuple[int, int, int, int]) -> bool:
        if sz_val == 0 and sha_val == _EMPTY_FILE_SHA256:
            return (
                expected_stub_dev_ino is not None
                and (st_val[0], st_val[1]) == expected_stub_dev_ino
            )
        return (sha_val, sz_val) in auth_non_empty

    hs = _hash_and_stat_file(final_path)
    if hs is None:
        if not final_path.exists():
            return True
        raise ExportDestinationOwnershipConflictError(
            f"Refusing to unlink '{final_path}': live file changed concurrently or could not be verified."
        )
    live_sha, live_sz, st_before = hs
    if not _matches_ownership(live_sha, live_sz, st_before):
        raise ExportDestinationOwnershipConflictError(
            f"Refusing to unlink '{final_path}': live file ({live_sha[:12]}, {live_sz}B, "
            f"inode={st_before[0]}:{st_before[1]}) does not match this export's verified ownership."
        )
    # Narrow TOCTOU immediately before unlink
    st_now = _stat_identity(final_path)
    if st_now is None:
        return True
    if st_now != st_before:
        hs2 = _hash_and_stat_file(final_path)
        if hs2 is None:
            if not final_path.exists():
                return True
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to unlink '{final_path}': live file changed immediately before unlink."
            )
        if not _matches_ownership(hs2[0], hs2[1], hs2[2]):
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to unlink '{final_path}': live file was replaced by another writer before unlink."
            )
    final_path.unlink(missing_ok=True)
    _fsync_dir_best_effort(final_path.parent)
    if final_path.exists():
        raise OSError(f"Failed to remove newly created output '{final_path}'.")
    return True


def _verify_destination_before_forward_publish(
    final_path: Path,
    *,
    was_preexisting: bool,
    expected_original_identity: Optional[Tuple[str, int]] = None,
    expected_stub_stat: Optional[Tuple[int, int, int, int]] = None,
) -> None:
    """
    Verifies immediately before a forward `os.replace(staged_path, final_path)` that
    `final_path` is STILL either:
      - the exact approved pre-existing file `(sha256, size)` snapshotted at approval/backup
        (when `was_preexisting=True`), OR
      - the exact 0-byte reservation stub `(st_dev, st_ino, size==0, empty_sha256)` claimed by
        this export operation (when `was_preexisting=False`).

    Raises `ExportDestinationOwnershipConflictError` on any divergence, symlink swap,
    disappearance, or missing ownership evidence so a competing writer's newer file is never
    silently overwritten.

    Platform limitation: neither POSIX `rename()` nor standard Win32 `MoveFileExW`/`ReplaceFileW`
    provides kernel-atomic content-CAS replacement without exclusive OS locks/oplocks; verifying
    `(sha256, size, lstat)` immediately prior to `os.replace` narrows any remaining concurrency
    window to the final syscall boundary.
    """
    if final_path.is_symlink():
        raise ExportDestinationOwnershipConflictError(
            f"Refusing to publish '{final_path.name}': destination became a symlink."
        )
    hs = _hash_and_stat_file(final_path)
    if hs is None:
        raise ExportDestinationOwnershipConflictError(
            f"Refusing to publish '{final_path.name}': destination is missing, non-regular, "
            "or changed concurrently during pre-publish verification."
        )
    live_sha, live_sz, live_st = hs

    if was_preexisting:
        if expected_original_identity is None:
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to publish '{final_path.name}': missing approved baseline identity."
            )
        exp_sha = str(expected_original_identity[0] or "").strip().lower()
        exp_sz = int(expected_original_identity[1])
        if not exp_sha or exp_sz < 0:
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to publish '{final_path.name}': invalid approved baseline identity."
            )
        if live_sha != exp_sha or live_sz != exp_sz:
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to publish '{final_path.name}': destination was modified by another "
                f"writer after overwrite approval (expected {exp_sha[:12]}/{exp_sz}B, "
                f"found {live_sha[:12]}/{live_sz}B)."
            )
    else:
        if expected_stub_stat is None:
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to publish '{final_path.name}': missing reservation stub ownership evidence."
            )
        exp_dev, exp_ino, exp_stub_sz, _exp_mtime = expected_stub_stat
        if (
            live_sz != 0
            or exp_stub_sz != 0
            or live_sha != _EMPTY_FILE_SHA256
            or live_st[0] != exp_dev
            or live_st[1] != exp_ino
        ):
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to publish '{final_path.name}': reserved destination is no longer "
                f"this export's 0-byte reservation stub (live size={live_sz}B, inode match="
                f"{live_st[0] == exp_dev and live_st[1] == exp_ino})."
            )

    # Re-check lstat immediately prior to os.replace to narrow TOCTOU to the final syscall boundary
    st_now = _stat_identity(final_path)
    if st_now != live_st:
        raise ExportDestinationOwnershipConflictError(
            f"Refusing to publish '{final_path.name}': destination changed immediately before publish."
        )


def _restore_file_from_verified_backup(
    final_path: Path,
    backup_path: Path,
    expected_sha256: str,
    expected_size: int,
    *,
    require_live_identity: Optional[Tuple[str, int]] = None,
    allow_missing_live: bool = True,
) -> None:
    """
    Restores `final_path` from `backup_path` via a sibling exclusive temporary file:
      1. If `final_path` already matches `(expected_sha256, expected_size)`, returns immediately.
      2. When `require_live_identity` is supplied, verifies `final_path` still matches
         `require_live_identity` BEFORE staging the backup AND again immediately BEFORE
         `os.replace`, raising `ExportDestinationOwnershipConflictError` if another writer
         replaced `final_path`.
      3. Verifies `backup_path` matches `(expected_sha256, expected_size)`.
      4. Writes verified backup bytes into an exclusively created sibling temp file, fsyncs,
         verifies temp bytes, atomically replaces `final_path`, fsyncs parent dir, and verifies
         `final_path` matches `(expected_sha256, expected_size)`.
      5. Never deletes `backup_path`; caller unlinks `backup_path` only after full verification.

    Platform limitation: neither POSIX `rename()` nor standard Win32 `MoveFileExW`/`ReplaceFileW`
    provides kernel-atomic content-CAS replacement without exclusive OS locks/oplocks; re-verifying
    `(sha256, size, stat)` immediately prior to `os.replace` eliminates the backup-staging window
    and narrows the race to the final syscall boundary.
    """
    exp_sha = str(expected_sha256 or "").strip().lower()
    exp_sz = int(expected_size)
    req_norm: Optional[Tuple[str, int]] = None
    if require_live_identity is not None:
        req_norm = (str(require_live_identity[0] or "").strip().lower(), int(require_live_identity[1]))

    def _check_live_ownership() -> bool:
        """Returns True if already restored to expected backup bytes; raises on conflict."""
        if not final_path.exists():
            if req_norm is not None and not allow_missing_live:
                raise ExportDestinationOwnershipConflictError(
                    f"Refusing to restore '{final_path}': live file disappeared unexpectedly."
                )
            return False
        hs = _hash_and_stat_file(final_path)
        if hs is None:
            if not final_path.exists():
                if req_norm is not None and not allow_missing_live:
                    raise ExportDestinationOwnershipConflictError(
                        f"Refusing to restore '{final_path}': live file disappeared concurrently."
                    )
                return False
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to restore '{final_path}': live file changed concurrently during verification."
            )
        cur_sha, cur_sz, _st = hs
        if cur_sha == exp_sha and cur_sz == exp_sz:
            return True
        if req_norm is not None and (cur_sha, cur_sz) != req_norm:
            raise ExportDestinationOwnershipConflictError(
                f"Refusing to restore '{final_path}': live bytes ({cur_sha[:12]}, {cur_sz}B) "
                f"no longer match this export's staged output ({req_norm[0][:12]}, {req_norm[1]}B)."
            )
        return False

    if _check_live_ownership():
        return

    if not backup_path.is_file():
        raise FileNotFoundError(f"Rollback backup '{backup_path}' is missing.")
    bak_bytes = backup_path.read_bytes()
    bak_sha = hashlib.sha256(bak_bytes).hexdigest().lower()
    if bak_sha != exp_sha or len(bak_bytes) != exp_sz:
        raise OSError(
            f"Rollback backup '{backup_path}' failed integrity check: "
            f"expected ({exp_sha[:12]}, {exp_sz}), got ({bak_sha[:12]}, {len(bak_bytes)})."
        )

    restore_tmp = final_path.parent / (
        f".{final_path.name}.restore_tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    )
    try:
        _write_bytes_exclusive_verified(restore_tmp, bak_bytes)
        # Re-verify live ownership immediately before atomic replace to catch TOCTOU edits
        if req_norm is not None and _check_live_ownership():
            try:
                if restore_tmp.exists():
                    restore_tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return
        os.replace(str(restore_tmp), str(final_path))
        _fsync_dir_best_effort(final_path.parent)
        post_sha, post_sz = _sha256_and_size(final_path)
        if post_sha != exp_sha or post_sz != exp_sz:
            raise OSError(
                f"Restored destination '{final_path}' failed post-replace verification."
            )
    except BaseException:
        try:
            if restore_tmp.exists():
                restore_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _hash_file_sha256_and_size(path: Path) -> Optional[Tuple[str, int]]:
    try:
        if not path.exists() or not path.is_file():
            return None
        data = path.read_bytes()
        return hashlib.sha256(data).hexdigest(), len(data)
    except OSError:
        return None


def find_pending_export_rollback_records(directory: Path | str) -> List[Path]:
    """Discovers pending export rollback/intent recovery records in `directory`."""
    d = Path(directory).expanduser()
    if not d.exists() or not d.is_dir():
        return []
    return sorted(
        p for p in d.iterdir()
        if p.is_file() and p.name.startswith(".prismwake_export_recovery_") and p.name.endswith(".json")
    )


_EMPTY_FILE_SHA256 = hashlib.sha256(b"").hexdigest()

_ACTIVE_EXPORT_TX_LOCK = threading.Lock()
_ACTIVE_EXPORT_TRANSACTIONS: Set[str] = set()


def _register_active_export_transaction(tx_id: str) -> None:
    if tx_id:
        with _ACTIVE_EXPORT_TX_LOCK:
            _ACTIVE_EXPORT_TRANSACTIONS.add(tx_id)


def _unregister_active_export_transaction(tx_id: str) -> None:
    if tx_id:
        with _ACTIVE_EXPORT_TX_LOCK:
            _ACTIVE_EXPORT_TRANSACTIONS.discard(tx_id)


def _is_pid_alive_non_zombie(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD(0)
                if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            return False
    # POSIX / Linux: check /proc/<pid>/stat first to exclude zombies ('Z') and dead ('X')
    proc_stat = Path(f"/proc/{int(pid)}/stat")
    if proc_stat.exists():
        try:
            stat_txt = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                fields = stat_txt[rparen + 1:].strip().split()
                if fields and fields[0] in ("Z", "X", "x"):
                    return False
                return True
        except OSError:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_export_transaction_active(
    tx_id: str,
    owner_pid: Optional[int],
    state: str,
) -> bool:
    """
    Returns True when an export transaction is still actively executing in this process
    or in another live non-zombie process. Terminal/post-execution states (`committed`,
    `rollback_failed`) are never treated as active exports.
    """
    norm_state = str(state or "").strip().lower()
    if norm_state not in ("staging", "in_progress_staging", "committing"):
        return False
    if tx_id:
        with _ACTIVE_EXPORT_TX_LOCK:
            if tx_id in _ACTIVE_EXPORT_TRANSACTIONS:
                return True
    if owner_pid is not None:
        try:
            pid_int = int(owner_pid)
        except (TypeError, ValueError):
            pid_int = 0
        if pid_int > 0 and pid_int != os.getpid():
            return _is_pid_alive_non_zombie(pid_int)
    return False


def inspect_export_recovery_record(record_path: Path | str) -> Dict[str, Any]:
    """
    Safely inspects a `.prismwake_export_recovery_*.json` record without modifying any files.
    Distinguishes:
      - `is_committed_cleanup`: `state == "committed"` (final outputs are committed; only
        transaction-owned auxiliary files / record JSON may be cleaned up, and if
        `durability_sync_pending` is set, directory sync is retried before retiring the record).
      - `is_ambiguous_legacy`: `schema_version < 3` and `state` in
        `("staging", "in_progress_staging", "committing")`, where prior builds could leave the
        same record after either a committed export or an interrupted export.
      - `is_rollback_pending`: unambiguous interrupted or failed rollback awaiting recovery.
      - `is_active`: transaction is currently executing in this process or a live process.
    """
    rec_p = Path(record_path)
    if not rec_p.exists():
        return {
            "exists": False,
            "valid": False,
            "record_path": str(rec_p),
            "schema_version": 0,
            "state": "missing",
            "export_transaction_id": "",
            "owner_pid": None,
            "is_committed_cleanup": False,
            "is_ambiguous_legacy": False,
            "is_rollback_pending": False,
            "is_active": False,
            "durability_sync_pending": False,
            "durability_sync_error": "",
            "committed_outputs": [],
            "affected_destinations": [],
            "supported_resolution_actions": [],
            "error": "",
        }
    try:
        data = json.loads(rec_p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Recovery record root must be a JSON object.")
    except Exception as exc:
        return {
            "exists": True,
            "valid": False,
            "record_path": str(rec_p),
            "schema_version": 0,
            "state": "corrupt",
            "export_transaction_id": "",
            "owner_pid": None,
            "is_committed_cleanup": False,
            "is_ambiguous_legacy": False,
            "is_rollback_pending": True,
            "is_active": False,
            "durability_sync_pending": False,
            "durability_sync_error": "",
            "committed_outputs": [],
            "affected_destinations": [],
            "supported_resolution_actions": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
    schema_ver = int(data.get("schema_version") or 1)
    rec_state = str(data.get("state") or "rollback_failed").strip().lower()
    tx_id = str(data.get("export_transaction_id") or "")
    owner_pid = data.get("owner_pid")
    is_active = _is_export_transaction_active(tx_id, owner_pid, rec_state)
    is_committed = rec_state == "committed"
    is_ambiguous_legacy = (
        schema_ver < 3
        and rec_state in ("staging", "in_progress_staging", "committing")
    )
    is_rollback = (
        (not is_ambiguous_legacy)
        and rec_state in ("staging", "in_progress_staging", "committing", "rollback_failed")
    )
    return {
        "exists": True,
        "valid": True,
        "record_path": str(rec_p),
        "schema_version": schema_ver,
        "state": rec_state,
        "export_transaction_id": tx_id,
        "owner_pid": owner_pid,
        "is_committed_cleanup": is_committed,
        "is_ambiguous_legacy": is_ambiguous_legacy,
        "is_rollback_pending": is_rollback,
        "is_active": is_active,
        "durability_sync_pending": bool(data.get("durability_sync_pending", False)),
        "durability_sync_error": str(data.get("durability_sync_error") or ""),
        "committed_outputs": list(data.get("committed_outputs") or []),
        "affected_destinations": list(data.get("affected_destinations") or []),
        "supported_resolution_actions": (
            ["keep_live_and_clean_aux", "force_rollback_restore"]
            if is_ambiguous_legacy
            else []
        ),
        "error": "",
    }


def _write_export_recovery_record_detailed(
    save_dir: Path,
    tx_id: str,
    *,
    failed_restores: List[Dict[str, Any]],
    unremoved_new_outputs: Sequence[Any],
    affected_destinations: List[Path],
    cause_error: str,
    state: str = "rollback_failed",
    planned_backups: Optional[List[Dict[str, Any]]] = None,
    planned_new_outputs: Optional[List[Dict[str, Any]]] = None,
    staged_temp_paths: Optional[List[str]] = None,
    committed_outputs: Optional[List[Dict[str, Any]]] = None,
    remaining_backups: Optional[List[Dict[str, Any]]] = None,
    destination_ownership: Optional[Dict[str, str]] = None,
    durability_sync_pending: bool = False,
    durability_sync_error: str = "",
    owner_pid: Optional[int] = None,
    strict: bool = False,
    allow_post_replace_sync_uncertain: bool = False,
) -> Tuple[Optional[Path], bool, str]:
    """
    Publishes a schema-v3 export recovery record atomically and returns:
      `(record_path, sync_verified, sync_error)`
    Distinguishes:
      - write/replace failure before visibility (raises when `strict=True`), vs.
      - post-replace directory sync I/O failure when `allow_post_replace_sync_uncertain=True`
        (marker is already visible & hash-verified on disk, so returns `(rec_path, False, err)`
        instead of pretending durability succeeded or rolling back a visible commit marker).
    """
    rec_name = f".prismwake_export_recovery_{tx_id or secrets.token_hex(6)}.json"
    rec_path = save_dir / rec_name
    serialized_unremoved: List[Any] = []
    for item in unremoved_new_outputs:
        if isinstance(item, dict):
            serialized_unremoved.append(dict(item))
        else:
            serialized_unremoved.append(str(item))
    payload: Dict[str, Any] = {
        "schema_version": 3,
        "state": str(state or "rollback_failed"),
        "export_transaction_id": tx_id,
        "owner_pid": int(owner_pid if owner_pid is not None else os.getpid()),
        "created_at_utc": time.time(),
        "cause_error": cause_error,
        "affected_destinations": [str(p) for p in affected_destinations],
        "failed_restores": failed_restores,
        "unremoved_new_outputs": serialized_unremoved,
        "planned_backups": list(planned_backups or []),
        "planned_new_outputs": list(planned_new_outputs or []),
        "staged_temp_paths": [str(sp) for sp in (staged_temp_paths or [])],
        "committed_outputs": list(committed_outputs or []),
        "remaining_backups": list(remaining_backups or []),
        "destination_ownership": dict(destination_ownership or {}),
        "durability_sync_pending": bool(durability_sync_pending),
        "durability_sync_error": str(durability_sync_error or ""),
    }
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    exp_sha = hashlib.sha256(raw).hexdigest().lower()
    exp_sz = len(raw)
    tmp_rec = save_dir / f".{rec_name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    try:
        _write_bytes_exclusive_verified(tmp_rec, raw)
        os.replace(str(tmp_rec), str(rec_path))
        replaced = True
        got_sha, got_sz = _sha256_and_size(rec_path)
        if got_sha != exp_sha or got_sz != exp_sz:
            raise OSError(f"Recovery record post-replace verification failed for '{rec_path}'.")
        try:
            synced, unsupported_reason = _fsync_dir_checked(save_dir)
            if synced:
                return rec_path, True, ""
            return rec_path, False, str(unsupported_reason or "")
        except OSError as sync_exc:
            if allow_post_replace_sync_uncertain:
                return rec_path, False, f"{type(sync_exc).__name__}: {sync_exc}"
            raise
    except BaseException:
        if not replaced:
            try:
                tmp_rec.unlink(missing_ok=True)
            except OSError:
                pass
        if strict:
            raise
        return None, False, ""


def _write_export_rollback_recovery_record(
    save_dir: Path,
    tx_id: str,
    *,
    failed_restores: List[Dict[str, Any]],
    unremoved_new_outputs: Sequence[Any],
    affected_destinations: List[Path],
    cause_error: str,
    state: str = "rollback_failed",
    planned_backups: Optional[List[Dict[str, Any]]] = None,
    planned_new_outputs: Optional[List[Dict[str, Any]]] = None,
    staged_temp_paths: Optional[List[str]] = None,
    committed_outputs: Optional[List[Dict[str, Any]]] = None,
    remaining_backups: Optional[List[Dict[str, Any]]] = None,
    destination_ownership: Optional[Dict[str, str]] = None,
    durability_sync_pending: bool = False,
    durability_sync_error: str = "",
    owner_pid: Optional[int] = None,
    strict: bool = False,
) -> Optional[Path]:
    rec_path, _synced, _sync_err = _write_export_recovery_record_detailed(
        save_dir,
        tx_id,
        failed_restores=failed_restores,
        unremoved_new_outputs=unremoved_new_outputs,
        affected_destinations=affected_destinations,
        cause_error=cause_error,
        state=state,
        planned_backups=planned_backups,
        planned_new_outputs=planned_new_outputs,
        staged_temp_paths=staged_temp_paths,
        committed_outputs=committed_outputs,
        remaining_backups=remaining_backups,
        destination_ownership=destination_ownership,
        durability_sync_pending=durability_sync_pending,
        durability_sync_error=durability_sync_error,
        owner_pid=owner_pid,
        strict=strict,
        allow_post_replace_sync_uncertain=False,
    )
    return rec_path


def _rewrite_recovery_record_atomic(rec_p: Path, data: Dict[str, Any]) -> bool:
    raw = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
    exp_sha = hashlib.sha256(raw).hexdigest().lower()
    exp_sz = len(raw)
    tmp_rec = rec_p.parent / f".{rec_p.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        _write_bytes_exclusive_verified(tmp_rec, raw)
        os.replace(str(tmp_rec), str(rec_p))
        _fsync_dir_checked(rec_p.parent)
        got_sha, got_sz = _sha256_and_size(rec_p)
        return got_sha == exp_sha and got_sz == exp_sz
    except BaseException:
        try:
            tmp_rec.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _normalize_new_output_entry(entry: Any) -> Dict[str, Any]:
    if isinstance(entry, dict):
        raw_dev = entry.get("stub_dev")
        raw_ino = entry.get("stub_ino")
        return {
            "final_path": str(entry.get("final_path") or ""),
            "staged_sha256": str(entry.get("staged_sha256") or ""),
            "staged_size": int(entry.get("staged_size") if entry.get("staged_size") is not None else -1),
            "is_reservation_stub": bool(entry.get("is_reservation_stub", False)),
            "allow_empty_stub": bool(entry.get("allow_empty_stub", False)),
            "stub_dev": int(raw_dev) if raw_dev is not None else None,
            "stub_ino": int(raw_ino) if raw_ino is not None else None,
            "ownership_state": str(entry.get("ownership_state") or ""),
        }
    return {
        "final_path": str(entry),
        "staged_sha256": "",
        "staged_size": -1,
        "is_reservation_stub": False,
        "allow_empty_stub": False,
        "stub_dev": None,
        "stub_ino": None,
        "ownership_state": "",
    }


def _stub_dev_ino_from_entry(norm_entry: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    s_dev = norm_entry.get("stub_dev")
    s_ino = norm_entry.get("stub_ino")
    if (norm_entry.get("is_reservation_stub") or norm_entry.get("allow_empty_stub")) and s_dev is not None and s_ino is not None:
        return (int(s_dev), int(s_ino))
    return None


def _new_output_matches_verified_ownership(
    live_info: Tuple[str, int],
    norm_entry: Dict[str, Any],
    *,
    live_stat: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[bool, bool]:
    """
    Returns `(is_verified_match, has_ownership_evidence)`.
    Requires explicit non-empty content identity (`staged_sha256` + `staged_size > 0`),
    or for 0-byte reservation stubs an exact `(stub_dev, stub_ino)` match (NEVER size 0 alone),
    before authorizing destructive removal under `preserve_user_edits=True`.
    """
    if norm_entry.get("ownership_state") == DestinationOwnershipState.CHANGED_BY_OTHER_WRITER:
        return (False, True)
    staged_sha = norm_entry["staged_sha256"]
    staged_sz = norm_entry["staged_size"]
    stub_dev_ino = _stub_dev_ino_from_entry(norm_entry)
    has_non_empty = bool(staged_sha and staged_sz > 0)
    has_stub_ev = stub_dev_ino is not None
    if not has_non_empty and not has_stub_ev:
        return (False, False)
    if live_info == (_EMPTY_FILE_SHA256, 0):
        if not has_stub_ev or live_stat is None:
            return (False, has_stub_ev)
        return ((live_stat[0], live_stat[1]) == stub_dev_ino, True)
    if has_non_empty and live_info == (staged_sha, staged_sz):
        return (True, True)
    return (False, True)


def _backup_target_allows_default_restore(
    live_info: Optional[Tuple[str, int]],
    item: Dict[str, Any],
) -> Tuple[bool, bool]:
    """
    Evaluates per-destination ownership before restoring a pre-existing file from backup
    under `preserve_user_edits=True`.
    Returns `(allowed_to_restore, missing_ownership_evidence)`:
      - If `live_info is None` (file missing on disk), restoring the verified prior copy is safe.
      - If the record explicitly marks `changed_by_other_writer` or `untouched_diverged`,
        this operation NEVER acquired ownership -> MUST preserve live bytes (`False, False`).
      - If `staged_sha256` / `staged_size >= 0` is absent (missing ownership evidence),
        MUST preserve live bytes (`False, True`) rather than assuming ownership.
      - Only when `live_info == (staged_sha256, staged_size)` (verified published by this
        operation) may default Retry overwrite `final_path` with its prior backup.
    """
    if live_info is None:
        return (True, False)
    if (
        item.get("ownership_state") == DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
        or bool(item.get("untouched_diverged", False))
    ):
        return (False, False)
    staged_sha = str(item.get("staged_sha256") or "").strip().lower()
    staged_sz = int(item.get("staged_size") if item.get("staged_size") is not None else -1)
    if not staged_sha or staged_sz < 0:
        return (False, True)
    return (live_info == (staged_sha, staged_sz), False)


def retry_export_rollback_recovery(
    record_path: Path | str,
    *,
    preserve_user_edits: bool = True,
    legacy_resolution: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Idempotently retries recovery or post-commit cleanup from a retained export recovery record.
      - Active export guard: returns `ok=False, active_export_in_progress=True` without touching files.
      - Legacy schema guard (`schema_version < 3` with `state` in `staging`/`in_progress_staging`/
        `committing`): refuses automatic destructive rollback by default (`legacy_resolution=None`),
        preserving all live outputs and backups and reporting `mode="ambiguous_legacy_record"`.
        Only performs cleanup (`legacy_resolution="keep_live_and_clean_aux"`) or rollback
        (`legacy_resolution="force_rollback_restore"`) when explicitly selected.
      - Post-commit cleanup (`state == "committed"`): NEVER modifies, restores, or deletes any
        committed final output file. If `durability_sync_pending` is set, re-verifies outputs and
        retries `_fsync_dir_checked` before retiring the record. Cleans ONLY verified auxiliary
        files (`.rollback_bak.`, `.staged.`, and the recovery JSON itself).
      - Rollback recovery (`staging` / `committing` / `rollback_failed`): requires verified
        per-destination ownership under `preserve_user_edits=True` (divergent untouched files and
        missing ownership evidence are explicit conflicts that preserve live bytes and backups).
    """
    rec_p = Path(record_path)
    if not rec_p.exists():
        return {
            "ok": True,
            "already_recovered": True,
            "mode": "already_recovered",
            "active_export_in_progress": False,
            "ambiguous_legacy_record": False,
            "supported_resolution_actions": [],
            "preserved_committed_outputs": [],
            "cleaned_auxiliary_files": [],
            "remaining_staged_temps": [],
            "restored_destinations": [],
            "removed_new_outputs": [],
            "skipped_user_modified_destinations": [],
            "remaining_failed_destinations": [],
            "retained_backups": {},
            "record_path": None,
        }

    try:
        data = json.loads(rec_p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Recovery record root must be a JSON object.")
    except Exception as exc:
        return {
            "ok": False,
            "already_recovered": False,
            "mode": "corrupt_record",
            "active_export_in_progress": False,
            "ambiguous_legacy_record": False,
            "supported_resolution_actions": [],
            "error": f"Unable to parse recovery record: {type(exc).__name__}: {exc}",
            "preserved_committed_outputs": [],
            "cleaned_auxiliary_files": [],
            "remaining_staged_temps": [],
            "restored_destinations": [],
            "removed_new_outputs": [],
            "skipped_user_modified_destinations": [],
            "remaining_failed_destinations": [],
            "retained_backups": {},
            "record_path": str(rec_p),
        }

    schema_ver = int(data.get("schema_version") or 1)
    rec_state = str(data.get("state") or "rollback_failed").strip().lower()
    tx_id = str(data.get("export_transaction_id") or "")
    owner_pid = data.get("owner_pid")

    # Guard against colliding with an actively running export transaction
    if _is_export_transaction_active(tx_id, owner_pid, rec_state):
        return {
            "ok": False,
            "already_recovered": False,
            "mode": "active_export_skipped",
            "active_export_in_progress": True,
            "ambiguous_legacy_record": False,
            "supported_resolution_actions": [],
            "error": "Export transaction is currently active; recovery deferred.",
            "preserved_committed_outputs": [],
            "cleaned_auxiliary_files": [],
            "remaining_staged_temps": [],
            "restored_destinations": [],
            "removed_new_outputs": [],
            "skipped_user_modified_destinations": [],
            "remaining_failed_destinations": [],
            "retained_backups": {},
            "record_path": str(rec_p),
        }

    # ------------------------------------------------------------------
    # LEGACY SCHEMA COMPATIBILITY GUARD (schema_version < 3 committing/staging)
    # Prior builds (v1/v2) emitted state="committing" without a separate
    # state="committed" marker, so a leftover record can represent EITHER
    # a committed export OR an interrupted export. Never guess destructively.
    # ------------------------------------------------------------------
    is_ambiguous_legacy = (
        schema_ver < 3
        and rec_state in ("staging", "in_progress_staging", "committing")
    )
    norm_legacy_res = str(legacy_resolution or "").strip().lower()
    if is_ambiguous_legacy and norm_legacy_res != "force_rollback_restore":
        if norm_legacy_res == "keep_live_and_clean_aux":
            # User explicitly chose to keep live outputs and clean only auxiliary files
            rec_state = "committed"
        else:
            preserved_live: List[str] = []
            retained_baks_legacy: Dict[str, str] = {}
            for item in list(data.get("planned_backups") or []):
                fp = str(item.get("final_path") or "")
                bp = str(item.get("backup_path") or "")
                if fp and Path(fp).exists() and fp not in preserved_live:
                    preserved_live.append(fp)
                if bp and Path(bp).exists():
                    retained_baks_legacy[fp or bp] = bp
            for raw_n in list(data.get("planned_new_outputs") or []):
                nitem = _normalize_new_output_entry(raw_n)
                fp = nitem["final_path"]
                if fp and Path(fp).exists() and fp not in preserved_live:
                    preserved_live.append(fp)
            return {
                "ok": False,
                "already_recovered": False,
                "mode": "ambiguous_legacy_record",
                "active_export_in_progress": False,
                "ambiguous_legacy_record": True,
                "schema_version": schema_ver,
                "supported_resolution_actions": ["keep_live_and_clean_aux", "force_rollback_restore"],
                "error": (
                    f"Ambiguous legacy schema-v{schema_ver} '{rec_state}' export record: "
                    "cannot distinguish a completed export from an interrupted export. "
                    "All live outputs and backups have been preserved."
                ),
                "preserved_committed_outputs": preserved_live,
                "cleaned_auxiliary_files": [],
                "remaining_staged_temps": [
                    str(sp) for sp in list(data.get("staged_temp_paths") or []) if Path(str(sp)).exists()
                ],
                "restored_destinations": [],
                "removed_new_outputs": [],
                "skipped_user_modified_destinations": preserved_live,
                "remaining_failed_destinations": [],
                "retained_backups": retained_baks_legacy,
                "record_path": str(rec_p),
            }

    # ------------------------------------------------------------------
    # POST-COMMIT AUXILIARY CLEANUP ONLY (Invariant 1 & Invariant 3)
    # ------------------------------------------------------------------
    if rec_state == "committed":
        preserved_outputs: List[str] = []
        committed_entries = list(data.get("committed_outputs") or [])
        for c_item in committed_entries:
            if isinstance(c_item, dict) and c_item.get("final_path"):
                preserved_outputs.append(str(c_item["final_path"]))
            elif isinstance(c_item, str) and c_item:
                preserved_outputs.append(c_item)
        if not preserved_outputs:
            preserved_outputs = [str(p) for p in list(data.get("affected_destinations") or [])]

        # Always verify directory sync before retiring a committed record (covers both
        # explicit durability_sync_pending=True and double-failure where updating the marker
        # itself hit EIO).
        sync_pending = False
        sync_retry_error = ""
        try:
            _fsync_dir_checked(rec_p.parent)
            data["durability_sync_pending"] = False
            data["durability_sync_error"] = ""
        except OSError as sync_exc:
            sync_pending = True
            sync_retry_error = f"{type(sync_exc).__name__}: {sync_exc}"
            data["durability_sync_pending"] = True
            data["durability_sync_error"] = sync_retry_error

        cleaned_aux: List[str] = []
        remaining_staged: List[str] = []
        for sp_s in list(data.get("staged_temp_paths") or []):
            sp_p = Path(str(sp_s))
            if sp_p.exists() and ".staged." in sp_p.name and sp_p.name.startswith("."):
                try:
                    sp_p.unlink(missing_ok=True)
                    _fsync_dir_best_effort(sp_p.parent)
                except OSError:
                    pass
                if sp_p.exists():
                    remaining_staged.append(str(sp_p))
                else:
                    cleaned_aux.append(str(sp_p))

        remaining_baks_list: List[Dict[str, Any]] = []
        retained_baks_map: Dict[str, str] = {}
        seen_bak_keys: Set[str] = set()
        for raw_b in list(data.get("remaining_backups") or []) + list(data.get("planned_backups") or []):
            if not isinstance(raw_b, dict):
                continue
            bak_s = str(raw_b.get("backup_path") or "")
            if not bak_s or bak_s in seen_bak_keys:
                continue
            seen_bak_keys.add(bak_s)
            bak_p = Path(bak_s)
            if bak_p.exists() and ".rollback_bak." in bak_p.name and bak_p.name.startswith("."):
                try:
                    bak_p.unlink(missing_ok=True)
                    _fsync_dir_best_effort(bak_p.parent)
                except OSError:
                    pass
                if bak_p.exists():
                    remaining_baks_list.append(dict(raw_b))
                    retained_baks_map[str(raw_b.get("final_path") or bak_s)] = str(bak_p)
                else:
                    cleaned_aux.append(str(bak_p))

        all_aux_clean = (not remaining_staged) and (not remaining_baks_list) and (not sync_pending)
        all_ok = False
        if all_aux_clean:
            try:
                rec_p.unlink(missing_ok=True)
                _fsync_dir_best_effort(rec_p.parent)
            except OSError:
                pass
            if not rec_p.exists():
                cleaned_aux.append(str(rec_p))
                all_ok = True
        else:
            data["state"] = "committed"
            data["staged_temp_paths"] = remaining_staged
            data["remaining_backups"] = remaining_baks_list
            data["planned_backups"] = []
            _rewrite_recovery_record_atomic(rec_p, data)

        return {
            "ok": all_ok,
            "already_recovered": False,
            "mode": "post_commit_cleanup",
            "active_export_in_progress": False,
            "ambiguous_legacy_record": False,
            "supported_resolution_actions": [],
            "durability_sync_pending": sync_pending,
            "durability_sync_error": sync_retry_error,
            "preserved_committed_outputs": preserved_outputs,
            "cleaned_auxiliary_files": cleaned_aux,
            "remaining_staged_temps": remaining_staged,
            "restored_destinations": [],
            "removed_new_outputs": [],
            "skipped_user_modified_destinations": [],
            "remaining_failed_destinations": [],
            "retained_backups": retained_baks_map,
            "record_path": None if all_ok else str(rec_p),
        }

    # ------------------------------------------------------------------
    # ROLLBACK RECOVERY (staging / in_progress_staging / committing / rollback_failed)
    # ------------------------------------------------------------------
    restored: List[str] = []
    removed_new: List[str] = []
    skipped_user_modified: List[str] = []
    cleaned_aux_rb: List[str] = []
    still_failed_restores: List[Dict[str, Any]] = []
    still_unremoved_new: List[Dict[str, Any]] = []
    still_planned_backups: List[Dict[str, Any]] = []
    still_planned_new: List[Dict[str, Any]] = []
    retained_backups: Dict[str, str] = {}

    # Clean up hidden .staged. temp files owned by this transaction and verify removal
    remaining_staged_temps: List[str] = []
    for sp_s in list(data.get("staged_temp_paths") or []):
        sp_p = Path(str(sp_s))
        if sp_p.exists() and ".staged." in sp_p.name and sp_p.name.startswith("."):
            try:
                sp_p.unlink(missing_ok=True)
                _fsync_dir_best_effort(sp_p.parent)
            except OSError:
                pass
            if sp_p.exists():
                remaining_staged_temps.append(str(sp_p))
            else:
                cleaned_aux_rb.append(str(sp_p))

    if rec_state in ("staging", "in_progress_staging", "committing"):
        for item in list(data.get("planned_backups") or []):
            final_p = Path(str(item["final_path"]))
            bak_p = Path(str(item["backup_path"]))
            exp_sha = str(item["sha256"])
            exp_sz = int(item["size"])
            live_info = _hash_file_sha256_and_size(final_p)
            if live_info is not None and live_info == (exp_sha, exp_sz):
                if bak_p.exists():
                    try:
                        bak_p.unlink(missing_ok=True)
                        _fsync_dir_best_effort(bak_p.parent)
                    except OSError:
                        pass
                    if bak_p.exists():
                        still_planned_backups.append({**item, "backup_cleanup_only": True})
                        retained_backups[str(final_p)] = str(bak_p)
                    else:
                        cleaned_aux_rb.append(str(bak_p))
                continue
            if preserve_user_edits:
                allowed, missing_ev = _backup_target_allows_default_restore(live_info, item)
                if not allowed:
                    skipped_user_modified.append(str(final_p))
                    still_planned_backups.append({
                        **item,
                        "user_modified": True,
                        "missing_ownership_evidence": missing_ev,
                        "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                    })
                    if bak_p.exists():
                        retained_backups[str(final_p)] = str(bak_p)
                    continue
            _req_live_comm: Optional[Tuple[str, int]] = None
            if preserve_user_edits and live_info is not None:
                _st_s = str(item.get("staged_sha256") or "").strip().lower()
                _st_z = int(item.get("staged_size") if item.get("staged_size") is not None else -1)
                if _st_s and _st_z >= 0:
                    _req_live_comm = (_st_s, _st_z)
            try:
                _restore_file_from_verified_backup(
                    final_p,
                    bak_p,
                    exp_sha,
                    exp_sz,
                    require_live_identity=_req_live_comm,
                    allow_missing_live=True,
                )
                restored.append(str(final_p))
                if bak_p.exists():
                    try:
                        bak_p.unlink(missing_ok=True)
                        _fsync_dir_best_effort(bak_p.parent)
                    except OSError:
                        pass
                    if bak_p.exists():
                        still_planned_backups.append({**item, "backup_cleanup_only": True})
                        retained_backups[str(final_p)] = str(bak_p)
                    else:
                        cleaned_aux_rb.append(str(bak_p))
            except ExportDestinationOwnershipConflictError as exc:
                skipped_user_modified.append(str(final_p))
                still_planned_backups.append({
                    **item,
                    "user_modified": True,
                    "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                    "last_retry_error": f"{type(exc).__name__}: {exc}",
                })
                if bak_p.exists():
                    retained_backups[str(final_p)] = str(bak_p)
            except BaseException as exc:
                still_planned_backups.append({**item, "last_retry_error": f"{type(exc).__name__}: {exc}"})
                if bak_p.exists():
                    retained_backups[str(final_p)] = str(bak_p)

        for raw_nitem in list(data.get("planned_new_outputs") or []):
            nitem = _normalize_new_output_entry(raw_nitem)
            np_path = Path(nitem["final_path"])
            live_hs = _hash_and_stat_file(np_path)
            if live_hs is None:
                continue
            live_info = (live_hs[0], live_hs[1])
            live_st = live_hs[2]
            if preserve_user_edits:
                matched, has_evidence = _new_output_matches_verified_ownership(
                    live_info, nitem, live_stat=live_st
                )
                if not matched:
                    skipped_user_modified.append(str(np_path))
                    still_planned_new.append({
                        **nitem,
                        "user_modified": True,
                        "missing_ownership_evidence": not has_evidence,
                        "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                    })
                    continue
            try:
                if preserve_user_edits:
                    _auth_new: List[Tuple[str, int]] = []
                    if nitem["staged_sha256"] and nitem["staged_size"] > 0:
                        _auth_new.append((nitem["staged_sha256"], nitem["staged_size"]))
                    _safe_unlink_owned_export_output(
                        np_path,
                        authorized_identities=_auth_new,
                        expected_stub_dev_ino=_stub_dev_ino_from_entry(nitem),
                    )
                else:
                    np_path.unlink(missing_ok=True)
                    _fsync_dir_best_effort(np_path.parent)
                if np_path.exists():
                    still_planned_new.append(nitem)
                else:
                    removed_new.append(str(np_path))
            except ExportDestinationOwnershipConflictError:
                skipped_user_modified.append(str(np_path))
                still_planned_new.append({
                    **nitem,
                    "user_modified": True,
                    "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                })
            except BaseException:
                still_planned_new.append(nitem)

        all_ok = (
            (not still_planned_backups)
            and (not still_planned_new)
            and (not skipped_user_modified)
            and (not remaining_staged_temps)
        )
        if all_ok:
            try:
                rec_p.unlink(missing_ok=True)
                _fsync_dir_best_effort(rec_p.parent)
            except OSError:
                pass
            if rec_p.exists():
                all_ok = False
        if not all_ok:
            data["planned_backups"] = still_planned_backups
            data["planned_new_outputs"] = still_planned_new
            data["staged_temp_paths"] = remaining_staged_temps
            _rewrite_recovery_record_atomic(rec_p, data)
        return {
            "ok": all_ok,
            "already_recovered": False,
            "mode": "rollback_recovery",
            "active_export_in_progress": False,
            "ambiguous_legacy_record": False,
            "supported_resolution_actions": [],
            "preserved_committed_outputs": [],
            "cleaned_auxiliary_files": cleaned_aux_rb,
            "remaining_staged_temps": remaining_staged_temps,
            "restored_destinations": restored,
            "removed_new_outputs": removed_new,
            "skipped_user_modified_destinations": skipped_user_modified,
            "remaining_failed_destinations": (
                [
                    str(x["final_path"])
                    for x in still_planned_backups
                    if not x.get("user_modified") and not x.get("backup_cleanup_only")
                ]
                + [str(x["final_path"]) for x in still_planned_new if not x.get("user_modified")]
            ),
            "retained_backups": retained_backups,
            "record_path": None if all_ok else str(rec_p),
        }

    # Unknown / unrecognized non-rollback state: handle conservatively without deleting user files
    if rec_state != "rollback_failed":
        return {
            "ok": False,
            "already_recovered": False,
            "mode": "unknown_state",
            "active_export_in_progress": False,
            "ambiguous_legacy_record": False,
            "supported_resolution_actions": [],
            "error": f"Unrecognized export recovery record state: {rec_state!r}",
            "preserved_committed_outputs": [],
            "cleaned_auxiliary_files": cleaned_aux_rb,
            "remaining_staged_temps": remaining_staged_temps,
            "restored_destinations": [],
            "removed_new_outputs": [],
            "skipped_user_modified_destinations": [],
            "remaining_failed_destinations": [],
            "retained_backups": {},
            "record_path": str(rec_p),
        }

    for item in list(data.get("failed_restores") or []):
        final_p = Path(str(item["final_path"]))
        bak_p = Path(str(item["backup_path"]))
        exp_sha = str(item["sha256"])
        exp_sz = int(item["size"])
        live_info = _hash_file_sha256_and_size(final_p)
        if live_info is not None and live_info == (exp_sha, exp_sz):
            if bak_p.exists():
                try:
                    bak_p.unlink(missing_ok=True)
                    _fsync_dir_best_effort(bak_p.parent)
                except OSError:
                    pass
                if bak_p.exists():
                    still_failed_restores.append({**item, "backup_cleanup_only": True})
                    retained_backups[str(final_p)] = str(bak_p)
                else:
                    cleaned_aux_rb.append(str(bak_p))
            continue
        if preserve_user_edits:
            allowed, missing_ev = _backup_target_allows_default_restore(live_info, item)
            if not allowed:
                skipped_user_modified.append(str(final_p))
                still_failed_restores.append({
                    **item,
                    "user_modified": True,
                    "missing_ownership_evidence": missing_ev,
                    "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                })
                if bak_p.exists():
                    retained_backups[str(final_p)] = str(bak_p)
                continue
        _req_live_rb: Optional[Tuple[str, int]] = None
        if preserve_user_edits and live_info is not None:
            _st_s2 = str(item.get("staged_sha256") or "").strip().lower()
            _st_z2 = int(item.get("staged_size") if item.get("staged_size") is not None else -1)
            if _st_s2 and _st_z2 >= 0:
                _req_live_rb = (_st_s2, _st_z2)
        try:
            _restore_file_from_verified_backup(
                final_p,
                bak_p,
                exp_sha,
                exp_sz,
                require_live_identity=_req_live_rb,
                allow_missing_live=True,
            )
            restored.append(str(final_p))
            if bak_p.exists():
                try:
                    bak_p.unlink(missing_ok=True)
                    _fsync_dir_best_effort(bak_p.parent)
                except OSError:
                    pass
                if bak_p.exists():
                    still_failed_restores.append({**item, "backup_cleanup_only": True})
                    retained_backups[str(final_p)] = str(bak_p)
                else:
                    cleaned_aux_rb.append(str(bak_p))
        except ExportDestinationOwnershipConflictError as exc:
            skipped_user_modified.append(str(final_p))
            still_failed_restores.append({
                **item,
                "user_modified": True,
                "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                "last_retry_error": f"{type(exc).__name__}: {exc}",
            })
            if bak_p.exists():
                retained_backups[str(final_p)] = str(bak_p)
        except BaseException as exc:
            still_failed_restores.append({**item, "last_retry_error": f"{type(exc).__name__}: {exc}"})
            if bak_p.exists():
                retained_backups[str(final_p)] = str(bak_p)

    for raw_new in list(data.get("unremoved_new_outputs") or []):
        nitem = _normalize_new_output_entry(raw_new)
        np_path = Path(nitem["final_path"])
        live_hs = _hash_and_stat_file(np_path)
        if live_hs is None:
            continue
        live_info = (live_hs[0], live_hs[1])
        live_st = live_hs[2]
        if preserve_user_edits:
            matched, has_evidence = _new_output_matches_verified_ownership(
                live_info, nitem, live_stat=live_st
            )
            if not matched:
                skipped_user_modified.append(str(np_path))
                still_unremoved_new.append({
                    **nitem,
                    "user_modified": True,
                    "missing_ownership_evidence": not has_evidence,
                    "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                })
                continue
        try:
            if preserve_user_edits:
                _auth_new2: List[Tuple[str, int]] = []
                if nitem["staged_sha256"] and nitem["staged_size"] > 0:
                    _auth_new2.append((nitem["staged_sha256"], nitem["staged_size"]))
                _safe_unlink_owned_export_output(
                    np_path,
                    authorized_identities=_auth_new2,
                    expected_stub_dev_ino=_stub_dev_ino_from_entry(nitem),
                )
            else:
                np_path.unlink(missing_ok=True)
                _fsync_dir_best_effort(np_path.parent)
            if np_path.exists():
                still_unremoved_new.append(nitem)
            else:
                removed_new.append(str(np_path))
        except ExportDestinationOwnershipConflictError:
            skipped_user_modified.append(str(np_path))
            still_unremoved_new.append({
                **nitem,
                "user_modified": True,
                "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
            })
        except BaseException:
            still_unremoved_new.append(nitem)

    all_ok = (
        (not still_failed_restores)
        and (not still_unremoved_new)
        and (not skipped_user_modified)
        and (not remaining_staged_temps)
    )
    if all_ok:
        try:
            rec_p.unlink(missing_ok=True)
            _fsync_dir_best_effort(rec_p.parent)
        except OSError:
            pass
        if rec_p.exists():
            all_ok = False
    if not all_ok:
        data["failed_restores"] = still_failed_restores
        data["unremoved_new_outputs"] = still_unremoved_new
        data["staged_temp_paths"] = remaining_staged_temps
        _rewrite_recovery_record_atomic(rec_p, data)

    return {
        "ok": all_ok,
        "already_recovered": False,
        "mode": "rollback_recovery",
        "active_export_in_progress": False,
        "ambiguous_legacy_record": False,
        "supported_resolution_actions": [],
        "preserved_committed_outputs": [],
        "cleaned_auxiliary_files": cleaned_aux_rb,
        "remaining_staged_temps": remaining_staged_temps,
        "restored_destinations": restored,
        "removed_new_outputs": removed_new,
        "skipped_user_modified_destinations": skipped_user_modified,
        "remaining_failed_destinations": (
            [
                str(x["final_path"])
                for x in still_failed_restores
                if not x.get("user_modified") and not x.get("backup_cleanup_only")
            ]
            + [str(x["final_path"]) for x in still_unremoved_new if not x.get("user_modified")]
        ),
        "retained_backups": retained_backups,
        "record_path": None if all_ok else str(rec_p),
    }

_StubStats = Dict[Path, Tuple[int, int, int, int]]


def _claim_export_stub(path: Path, claims: _StubStats) -> None:
    """Keep the identity of the file we opened, even if the name changes hands."""
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        st = os.fstat(fd)
        claims[path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    finally:
        os.close(fd)


def _release_export_stubs(claims: _StubStats) -> None:
    for path, identity in claims.items():
        try:
            _safe_unlink_owned_export_output(
                path, authorized_identities=[], expected_stub_dev_ino=identity[:2]
            )
        except OSError:
            # A replaced or inaccessible file must survive reservation failure.
            continue


def reserve_shared_export_paths(
    save_dir: Path | str,
    *,
    prefix: str = "Prismwake",
    extensions: Sequence[str] = (".png", ".exr"),
    timestamp_override: Optional[str] = None,
    claimed_stats_out: Optional[_StubStats] = None,
) -> Tuple[str, Dict[str, Path]]:
    """
    Atomically reserves a collision-proof shared basename (`{prefix}_{YYYYMMDD_HHMMSS_mmm}`)
    in `save_dir` across all requested `extensions` (e.g. `.png` and `.exr` or `.jxr`) so paired
    exports are guaranteed to share the exact same stem without overwriting any existing file.
    """
    dir_str = str(save_dir or "").strip()
    if not dir_str:
        raise OSError("Configured screenshot save directory path is empty.")
    if "\x00" in dir_str:
        raise OSError("Configured screenshot save directory path contains invalid characters.")

    target_dir = Path(dir_str).expanduser()
    if target_dir.exists() and not target_dir.is_dir():
        raise NotADirectoryError(
            f"Save location '{target_dir}' exists but is a file, not a directory."
        )
    target_dir.mkdir(parents=True, exist_ok=True)

    clean_prefix = str(prefix or "Prismwake").strip() or "Prismwake"
    if timestamp_override is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        base_stem = f"{clean_prefix}_{stamp}"
    elif timestamp_override == "":
        base_stem = clean_prefix
    else:
        base_stem = f"{clean_prefix}_{timestamp_override}"

    norm_exts = [ext if ext.startswith(".") else f".{ext}" for ext in extensions]

    with _EXPORT_RESERVATION_LOCK:
        if len(_RESERVED_EXPORT_STEMS) > 4096:
            _RESERVED_EXPORT_STEMS.clear()

        counter = 0
        while True:
            stem = base_stem if counter == 0 else f"{base_stem}_{counter}"
            stem_key = _normalize_path_key(target_dir / stem)
            cand_paths = {ext: target_dir / f"{stem}{ext}" for ext in norm_exts}

            if stem_key not in _RESERVED_EXPORT_STEMS and not any(
                p.exists() for p in cand_paths.values()
            ):
                claims: _StubStats = {}
                try:
                    for path in cand_paths.values():
                        _claim_export_stub(path, claims)
                except FileExistsError:
                    _release_export_stubs(claims)
                except BaseException:
                    _release_export_stubs(claims)
                    raise
                else:
                    if claimed_stats_out is not None:
                        claimed_stats_out.update(claims)
                    _RESERVED_EXPORT_STEMS.add(stem_key)
                    return stem, cand_paths
            counter += 1


def reserve_explicit_export_paths(
    explicit_base_path: Path | str,
    *,
    export_format: str,
    conflict_policy: str = "fail",
    overwrite_approved_paths: Optional[Iterable[Path | str]] = None,
    claimed_stats_out: Optional[_StubStats] = None,
) -> Tuple[str, Dict[str, Path], Set[str], List[Path]]:
    """
    Atomically validates and reserves all target paths for an explicit Save As path:
      - Returns `(final_stem, reserved_paths_by_ext, pre_existing_norm_keys, newly_claimed_stub_paths)`.
    """
    norm_fmt = normalize_export_format(export_format)
    policy = str(conflict_policy or "fail").strip().lower()
    if policy not in VALID_CONFLICT_POLICIES:
        raise ValueError(
            f"Invalid conflict_policy {conflict_policy!r}; expected one of {VALID_CONFLICT_POLICIES}."
        )

    parent_dir, req_stem, req_exts = _extract_stem_and_extensions_for_explicit_path(
        explicit_base_path, norm_fmt
    )
    if parent_dir.exists() and not parent_dir.is_dir():
        raise NotADirectoryError(
            f"Save location '{parent_dir}' exists but is a file, not a directory."
        )
    parent_dir.mkdir(parents=True, exist_ok=True)

    if policy == "auto_rename":
        stem, reserved_paths = reserve_shared_export_paths(
            parent_dir,
            prefix=req_stem,
            extensions=req_exts,
            timestamp_override="",
            claimed_stats_out=claimed_stats_out,
        )
        return stem, reserved_paths, set(), list(reserved_paths.values())

    approved_keys: Set[str] = set()
    if overwrite_approved_paths is not None:
        for ap in overwrite_approved_paths:
            approved_keys.add(_normalize_path_key(ap))

    with _EXPORT_RESERVATION_LOCK:
        target_paths: Dict[str, Path] = {
            ext: parent_dir / f"{req_stem}{ext}" for ext in req_exts
        }
        existing_on_disk: List[Path] = [
            p for p in target_paths.values() if p.exists()
        ]
        if existing_on_disk:
            if policy != "overwrite_approved":
                conflict_names = ", ".join(f"'{p.name}'" for p in existing_on_disk)
                raise UnapprovedOverwriteError(
                    f"Target export file(s) already exist ({conflict_names}) and overwrite was not approved.",
                    existing_paths=existing_on_disk,
                )
            unapproved: List[Path] = [
                p for p in existing_on_disk if _normalize_path_key(p) not in approved_keys
            ]
            if unapproved:
                unapproved_names = ", ".join(f"'{p.name}'" for p in unapproved)
                raise UnapprovedOverwriteError(
                    f"Refusing to overwrite existing companion file(s) ({unapproved_names}) "
                    "that were not explicitly approved for overwrite.",
                    existing_paths=unapproved,
                )

        pre_existing_keys: Set[str] = {_normalize_path_key(p) for p in existing_on_disk}
        claims: _StubStats = {}
        try:
            for ext, p in target_paths.items():
                pkey = _normalize_path_key(p)
                if pkey in pre_existing_keys:
                    continue
                try:
                    _claim_export_stub(p, claims)
                except FileExistsError as exc:
                    if policy == "overwrite_approved" and pkey in approved_keys:
                        pre_existing_keys.add(pkey)
                    else:
                        raise UnapprovedOverwriteError(
                            f"Concurrent file conflict detected on '{p.name}' without overwrite approval.",
                            existing_paths=[p],
                        ) from exc
        except BaseException:
            _release_export_stubs(claims)
            raise

        if claimed_stats_out is not None:
            claimed_stats_out.update(claims)
        _RESERVED_EXPORT_STEMS.add(_normalize_path_key(parent_dir / req_stem))
        return req_stem, target_paths, pre_existing_keys, list(claims)



def write_sdr_png_atomic(
    sdr_image_obj: Any,
    target_path: Path | str,
    *,
    allow_overwrite: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Tuple[Path, ExportVariantRecord]:
    """
    Atomically writes an 8-bit SDR PNG (`QPixmap`, `QImage`, `PIL.Image`, or `uint8` `np.ndarray`)
    to `target_path` via a sibling `.tmp` file, verifies non-zero size, and replaces `target_path`.
    """
    global _PNG_TMP_SEQ
    if cancel_check is not None and cancel_check():
        raise InterruptedError("SDR PNG export was cancelled before start.")

    dest = Path(target_path).expanduser()
    if dest.suffix.lower() not in (".png", ".jpg", ".jpeg", ".bmp"):
        dest = dest.with_suffix(".png")
    parent_dir = dest.parent
    parent_dir.mkdir(parents=True, exist_ok=True)

    ext = dest.suffix.lower()
    fmt = "JPEG" if ext in (".jpg", ".jpeg") else ("BMP" if ext == ".bmp" else "PNG")

    with _EXPORT_RESERVATION_LOCK:
        _PNG_TMP_SEQ += 1
        seq = _PNG_TMP_SEQ

    tmp_path = parent_dir / (
        f".{dest.name}.{os.getpid()}.{threading.get_ident()}.{time.perf_counter_ns()}.{seq}.tmp"
    )
    claimed_dest: Optional[Path] = None

    try:
        width = 0
        height = 0
        if hasattr(sdr_image_obj, "isNull") and hasattr(sdr_image_obj, "save"):
            if sdr_image_obj.isNull():
                raise RuntimeError("Rendered SDR screenshot image is empty (null QPixmap/QImage).")
            qimg = sdr_image_obj.toImage() if hasattr(sdr_image_obj, "toImage") else sdr_image_obj
            width = int(qimg.width())
            height = int(qimg.height())
            ok = qimg.save(str(tmp_path), fmt)
            if not ok:
                raise OSError(f"Qt image encoder failed to write {fmt} to '{dest}'.")
        elif isinstance(sdr_image_obj, Image.Image):
            width, height = sdr_image_obj.size
            save_kw = {"compress_level": 1} if fmt == "PNG" else {}
            sdr_image_obj.save(str(tmp_path), format=fmt, **save_kw)
        elif isinstance(sdr_image_obj, np.ndarray):
            arr = np.ascontiguousarray(sdr_image_obj[:, :, :3], dtype=np.uint8)
            height, width = int(arr.shape[0]), int(arr.shape[1])
            save_kw = {"compress_level": 1} if fmt == "PNG" else {}
            Image.fromarray(arr, mode="RGB").save(str(tmp_path), format=fmt, **save_kw)
        else:
            raise TypeError(f"Unsupported SDR image type for export: {type(sdr_image_obj)!r}")

        if cancel_check is not None and cancel_check():
            raise InterruptedError("SDR PNG export cancelled after encode.")

        if not tmp_path.exists() or tmp_path.stat().st_size <= 0:
            raise OSError(f"Temporary SDR image file '{tmp_path}' was empty or missing.")

        raw_bytes = tmp_path.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()

        try:
            with open(tmp_path, "r+b") as fh:
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass

        claims: _StubStats = {}
        claimed_stat: Optional[Tuple[int, int, int, int]] = None
        if allow_overwrite:
            final_dest = dest
        else:
            if not dest.exists():
                try:
                    _claim_export_stub(dest, claims)
                    claimed_dest = dest
                    claimed_stat = claims[dest]
                except FileExistsError:
                    pass
            if claimed_dest is None:
                counter = 1
                while True:
                    cand = parent_dir / f"{dest.stem}_{counter}{dest.suffix}"
                    try:
                        _claim_export_stub(cand, claims)
                        claimed_dest = cand
                        claimed_stat = claims[cand]
                        break
                    except FileExistsError:
                        counter += 1
            final_dest = claimed_dest
            _verify_destination_before_forward_publish(
                final_dest,
                was_preexisting=False,
                expected_stub_stat=claimed_stat,
            )

        os.replace(str(tmp_path), str(final_dest))
        rec = ExportVariantRecord(
            variant_role="sdr_png",
            file_path=str(final_dest),
            format_name=fmt,
            width=width,
            height=height,
            pixel_precision="uint8",
            file_size_bytes=len(raw_bytes),
            sha256_hex=sha,
        )
        return final_dest, rec

    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        if claimed_dest is not None:
            _exp_cdi = (claimed_stat[0], claimed_stat[1]) if claimed_stat is not None else None
            try:
                _safe_unlink_owned_export_output(
                    claimed_dest,
                    authorized_identities=[],
                    expected_stub_dev_ino=_exp_cdi,
                )
            except (OSError, ExportDestinationOwnershipConflictError):
                pass
        raise


def prepare_export_scrgb_pixels(
    hdr_doc: HdrCaptureDocument,
    *,
    redaction_boxes_crop: Optional[Sequence[Tuple[int, int, int, int, str, Optional[np.ndarray]]]] = None,
    annotations: Optional[Sequence[Any]] = None,
    annotation_white_nits: Optional[float] = None,
    composite_document_annotations: bool = True,
) -> np.ndarray:
    """
    Prepares the cropped linear-scRGB pixel buffer for HDR export (`.exr` or `.jxr`):
      - Verifies `hdr_doc.can_export_genuine_hdr` (`HdrSourceBuffer` present and unreleased).
      - Takes a clean snapshot copy so the immutable `HdrSourceBuffer` is never mutated.
      - Composites `annotations` (or `hdr_doc.annotations_snapshot` when `composite_document_annotations=True`)
        directly in linear-scRGB float space via `composite_annotations_linear_scrgb`, preserving
        untouched HDR background floats bit-for-bit.
      - Applies any explicit `redaction_boxes_crop` in-place so sensitive areas are irreversibly
        zeroed/overwritten in exported HDR files.
    """
    if not hdr_doc.can_export_genuine_hdr or hdr_doc.hdr_source is None:
        raise SdrSourceCannotExportHdrError(SDR_ONLY_HDR_DISABLED_REASON)

    eff_ann = (
        annotations
        if annotations is not None
        else (hdr_doc.annotations_snapshot if composite_document_annotations else ())
    )
    eff_ann_nits = (
        float(annotation_white_nits)
        if annotation_white_nits is not None
        else float(hdr_doc.annotation_reference_white_nits)
    )

    if eff_ann:
        scrgb_copy = composite_annotations_linear_scrgb(
            hdr_doc.hdr_source.pixels_readonly,
            eff_ann,
            annotation_white_nits=eff_ann_nits,
            crop_origin_xy=(float(hdr_doc.crop_metadata.crop_x), float(hdr_doc.crop_metadata.crop_y)),
            coord_scale_xy=(1.0, 1.0),
            target_dtype=hdr_doc.hdr_source.pixels_readonly.dtype,
        )
    else:
        scrgb_copy = hdr_doc.hdr_source.snapshot_copy()

    if redaction_boxes_crop:
        ws = float(hdr_doc.tone_map_params.white_scale)
        for ix0, iy0, ix1, iy1, col_hex, mask_arr in redaction_boxes_crop:
            apply_permanent_redaction_scrgb(
                scrgb_copy,
                ix0,
                iy0,
                ix1,
                iy1,
                color_hex=col_hex or "#000000",
                white_scale=ws,
                mask=mask_arr,
            )
    return scrgb_copy


def execute_hdr_studio_export(
    *,
    export_format: str,
    save_dir: Path | str,
    prefix: str = "Prismwake",
    sdr_image_obj: Optional[Any] = None,
    hdr_doc: Optional[HdrCaptureDocument] = None,
    exr_pixel_type: str = "HALF",
    exr_compression: str = "zip",
    jxr_pixel_type: str = "HALF",
    jxr_backend: Optional[WicJxrBackendProtocol] = None,
    allow_mock_test_backend: bool = False,
    redaction_boxes_crop: Optional[Sequence[Tuple[int, int, int, int, str, Optional[np.ndarray]]]] = None,
    annotations: Optional[Sequence[Any]] = None,
    annotation_white_nits: Optional[float] = None,
    explicit_base_path: Optional[Path | str] = None,
    allow_overwrite: bool = False,
    conflict_policy: Optional[str] = None,
    overwrite_approved_paths: Optional[Iterable[Path | str]] = None,
    overwrite_approved_identities: Optional[Mapping[str, Tuple[str, int]]] = None,
    prompt_conflict_callback: Optional[
        Callable[[ExportPathConflictReport], Tuple[str, Sequence[Path | str]]]
    ] = None,
    release_document_after_export: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
    simulate_second_write_failure: Optional[Callable[[Path], None]] = None,
    simulate_commit_replace_failure: Optional[Callable[[Path, Path, int], None]] = None,
    commit_phase_hook: Optional[Callable[[int, Path, Path], None]] = None,
    export_transaction_id: str = "",
    precomposited_scrgb: Optional[np.ndarray] = None,
) -> DualExportResult:
    """
    Executes single or paired screenshot export (`sdr_png`, `hdr_exr`, `dual_png_exr`,
    `hdr_jxr`, or `dual_png_jxr`) with full transactional staging and overwrite safety.
    """
    norm_fmt = normalize_export_format(export_format)
    cap_id = hdr_doc.capture_id if hdr_doc is not None else f"pw_sdr_{int(time.time() * 1000)}"

    is_hdr_fmt = norm_fmt in HDR_CAPABLE_EXPORT_FORMATS
    is_dual_fmt = norm_fmt in DUAL_EXPORT_FORMATS
    needs_sdr = norm_fmt in ("sdr_png", "dual_png_exr", "dual_png_jxr")
    needs_exr = norm_fmt in ("hdr_exr", "dual_png_exr")
    needs_jxr = norm_fmt in ("hdr_jxr", "dual_png_jxr")

    # 1. Upfront validation: never fabricate HDR from SDR, and never silently write mock .jxr in production
    if is_hdr_fmt:
        if hdr_doc is None or not hdr_doc.can_export_genuine_hdr:
            raise SdrSourceCannotExportHdrError(SDR_ONLY_HDR_DISABLED_REASON)
    if needs_jxr:
        from .jxr_wic import JXR_UNAVAILABLE_ACTIONABLE_MESSAGE, JxrCodecUnavailableError, get_active_jxr_backend
        eff_jxr_b = jxr_backend or get_active_jxr_backend()
        if getattr(eff_jxr_b, "is_mock_test_backend", False) and not allow_mock_test_backend:
            raise JxrCodecUnavailableError(
                "Refusing to export .jxr with mock test backend unless allow_mock_test_backend=True. "
                + JXR_UNAVAILABLE_ACTIONABLE_MESSAGE
            )
        if not eff_jxr_b.is_available():
            raise JxrCodecUnavailableError(JXR_UNAVAILABLE_ACTIONABLE_MESSAGE)

    # Prepare linear-composited scRGB buffer if we have an HDR document
    composited_scrgb: Optional[np.ndarray] = None
    if hdr_doc is not None and hdr_doc.can_export_genuine_hdr:
        if is_hdr_fmt or sdr_image_obj is None:
            if (
                precomposited_scrgb is not None
                and not redaction_boxes_crop
                and annotations is None
            ):
                composited_scrgb = np.ascontiguousarray(precomposited_scrgb[:, :, :3])
            else:
                composited_scrgb = prepare_export_scrgb_pixels(
                    hdr_doc,
                    redaction_boxes_crop=redaction_boxes_crop,
                    annotations=annotations,
                    annotation_white_nits=annotation_white_nits,
                )

    if needs_sdr and sdr_image_obj is None:
        if composited_scrgb is not None and hdr_doc is not None:
            sdr_image_obj = tone_map_scrgb_to_srgb(
                composited_scrgb, params=hdr_doc.tone_map_params
            )
        elif hdr_doc is not None and hdr_doc.sdr_preview_cache is not None:
            sdr_image_obj = hdr_doc.sdr_preview_cache
        else:
            raise HdrValidationError("SDR image object is required for SDR PNG or Dual export.")

    # 2. Determine target paths & enforce overwrite safety / atomic reservation
    pre_existing_keys: Set[str] = set()
    newly_claimed_stubs: List[Path] = []
    reserved_stats: _StubStats = {}

    if explicit_base_path is not None:
        eff_policy = conflict_policy
        eff_approved = overwrite_approved_paths
        if eff_policy is None:
            if prompt_conflict_callback is not None:
                eff_policy = "prompt"
            elif allow_overwrite and eff_approved is not None:
                eff_policy = "overwrite_approved"
            else:
                eff_policy = "fail"

        approved_baseline_identities: Dict[str, Tuple[str, int]] = {}
        caller_bound_identities = False
        if overwrite_approved_identities is not None:
            caller_bound_identities = True
            for _ak, _av in overwrite_approved_identities.items():
                if _av is not None and len(_av) == 2:
                    approved_baseline_identities[_normalize_path_key(_ak)] = (
                        str(_av[0] or "").strip().lower(),
                        int(_av[1]),
                    )
        if eff_policy == "prompt":
            caller_bound_identities = True
            report = inspect_export_path_conflicts(explicit_base_path, norm_fmt)
            approved_baseline_identities.update(report.existing_file_identities)
            if report.has_conflicts:
                if prompt_conflict_callback is None:
                    raise UnapprovedOverwriteError(
                        "Target export file(s) already exist and no prompt_conflict_callback was provided.",
                        existing_paths=report.existing_paths,
                    )
                decision, approved_from_cb = prompt_conflict_callback(report)
                norm_dec = str(decision or "cancel").strip().lower()
                if norm_dec in ("cancel", "abort", "no"):
                    if release_document_after_export and hdr_doc is not None:
                        hdr_doc.release()
                    return DualExportResult(
                        ok=False,
                        export_format=norm_fmt,
                        capture_id=cap_id,
                        shared_basename=report.requested_stem,
                        cancelled=True,
                        error_message="Export cancelled by user at overwrite confirmation.",
                    )
                elif norm_dec in ("auto_rename", "rename", "keep_both", "keep_existing"):
                    eff_policy = "auto_rename"
                elif norm_dec in ("overwrite", "overwrite_approved", "replace"):
                    eff_policy = "overwrite_approved"
                    eff_approved = approved_from_cb
                else:
                    raise ValueError(f"Unsupported conflict prompt decision: {decision!r}")
            else:
                eff_policy = "fail"

        stem, reserved_paths, pre_existing_keys, newly_claimed_stubs = reserve_explicit_export_paths(
            explicit_base_path,
            export_format=norm_fmt,
            conflict_policy=eff_policy,
            overwrite_approved_paths=eff_approved,
            claimed_stats_out=reserved_stats,
        )
    else:
        if norm_fmt == "dual_png_exr":
            req_exts: Tuple[str, ...] = (".png", ".exr")
        elif norm_fmt == "dual_png_jxr":
            req_exts = (".png", ".jxr")
        elif norm_fmt == "hdr_exr":
            req_exts = (".exr",)
        elif norm_fmt == "hdr_jxr":
            req_exts = (".jxr",)
        else:
            req_exts = (".png",)
        approved_baseline_identities = {}
        caller_bound_identities = False
        stem, reserved_paths = reserve_shared_export_paths(
            save_dir, prefix=prefix, extensions=req_exts, claimed_stats_out=reserved_stats
        )
        newly_claimed_stubs = list(reserved_paths.values())

    # Never adopt a competing file by re-reading a path after claiming its companion.
    claimed_stub_stats = {
        _normalize_path_key(path): identity for path, identity in reserved_stats.items()
    }

    stale_approval_conflicts: List[Tuple[Path, str]] = []
    for _rp_chk in reserved_paths.values():
        _rk_chk = _normalize_path_key(_rp_chk)
        if _rk_chk in pre_existing_keys:
            if _rk_chk in approved_baseline_identities:
                try:
                    _verify_destination_before_forward_publish(
                        _rp_chk,
                        was_preexisting=True,
                        expected_original_identity=approved_baseline_identities[_rk_chk],
                    )
                except ExportDestinationOwnershipConflictError as _stale_exc:
                    stale_approval_conflicts.append((_rp_chk, str(_stale_exc)))
            elif caller_bound_identities:
                stale_approval_conflicts.append((
                    _rp_chk,
                    f"Refusing to overwrite '{_rp_chk.name}': file did not have a bound baseline identity at overwrite approval.",
                ))
            else:
                _bi = _hash_file_sha256_and_size(_rp_chk)
                if _bi is not None:
                    approved_baseline_identities[_rk_chk] = _bi

    if stale_approval_conflicts:
        for _rp_s in newly_claimed_stubs:
            _sk_s = _normalize_path_key(_rp_s)
            _exp_st = claimed_stub_stats.get(_sk_s)
            _exp_di = (_exp_st[0], _exp_st[1]) if _exp_st is not None else None
            try:
                _safe_unlink_owned_export_output(
                    _rp_s,
                    authorized_identities=[],
                    expected_stub_dev_ino=_exp_di,
                )
            except (OSError, ExportDestinationOwnershipConflictError):
                pass
        if release_document_after_export and hdr_doc is not None:
            hdr_doc.release()
        _conf_paths = [cp for cp, _ in stale_approval_conflicts]
        _conf_ownership = {
            str(cp): DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
            for cp in _conf_paths
        }
        return DualExportResult(
            ok=False,
            export_format=norm_fmt,
            capture_id=cap_id,
            shared_basename=stem,
            partial_failure=False,
            rollback_succeeded=True,
            cancelled=False,
            failed_stage="overwrite_approval_stale",
            affected_destinations=_conf_paths,
            skipped_user_modified_destinations=_conf_paths,
            destination_ownership=_conf_ownership,
            lifecycle_state=ExportLifecycleState.FAILED,
            error_message=(
                "CONFLICT: Overwrite approval is stale because destination file(s) changed "
                f"after confirmation ({'; '.join(msg for _, msg in stale_approval_conflicts)}); "
                "all live files were preserved untouched."
            ),
        )

    sdr_saved_path: Optional[Path] = None
    hdr_exr_saved_path: Optional[Path] = None
    hdr_jxr_saved_path: Optional[Path] = None
    decoded_exr: Optional[OpenExrDecodedImage] = None
    decoded_jxr: Optional[JxrDecodedImage] = None
    variants: List[ExportVariantRecord] = []
    staged_replacements: List[Tuple[Path, Path]] = []
    sdr_was_preexisting = False
    hdr_was_preexisting = False

    eff_tx_id = str(export_transaction_id or "").strip() or (
        f"tx_{cap_id}_{stem}_{os.getpid()}_{time.perf_counter_ns()}"
    )
    use_staged_commit = True
    write_staging_intent_record = (
        bool(is_dual_fmt)
        or bool(pre_existing_keys)
        or (simulate_commit_replace_failure is not None)
        or (commit_phase_hook is not None)
    )
    def _make_staged_path(dest_p: Path) -> Path:
        return dest_p.parent / (
            f".{dest_p.name}.staged.{os.getpid()}.{threading.get_ident()}.{time.perf_counter_ns()}{dest_p.suffix}"
        )

    preassigned_staged_paths: Dict[str, Path] = {
        _normalize_path_key(rp): _make_staged_path(rp)
        for rp in reserved_paths.values()
    }

    def _staged_path_for(dest_p: Path) -> Path:
        k = _normalize_path_key(dest_p)
        if k not in preassigned_staged_paths:
            preassigned_staged_paths[k] = _make_staged_path(dest_p)
        return preassigned_staged_paths[k]

    commit_intent_record_path: Optional[Path] = None
    pending_cleanup_record_path: Optional[Path] = None
    remaining_cleanup_files: List[Path] = []
    commit_durability_uncertain = False
    durability_sync_verified = True
    durability_sync_error = ""
    destination_ownership: Dict[str, str] = {}
    for _rp_o in reserved_paths.values():
        _rk_o = _normalize_path_key(_rp_o)
        destination_ownership[str(_rp_o)] = (
            DestinationOwnershipState.UNTOUCHED
            if _rk_o in pre_existing_keys
            else DestinationOwnershipState.RESERVED
        )
    keep_recovery_record = False
    stub_keys_set = {_normalize_path_key(rp) for rp in newly_claimed_stubs}
    _register_active_export_transaction(eff_tx_id)

    try:
        if write_staging_intent_record and newly_claimed_stubs:
            intent_dir = newly_claimed_stubs[0].parent
            commit_intent_record_path = _write_export_rollback_recovery_record(
                intent_dir,
                eff_tx_id,
                failed_restores=[],
                unremoved_new_outputs=[],
                affected_destinations=list(newly_claimed_stubs),
                cause_error="in_progress_staging",
                state="staging",
                planned_backups=[],
                planned_new_outputs=[
                    {
                        "final_path": str(rp),
                        "staged_sha256": _EMPTY_FILE_SHA256,
                        "staged_size": 0,
                        "is_reservation_stub": True,
                        **(
                            {
                                "stub_dev": claimed_stub_stats[_normalize_path_key(rp)][0],
                                "stub_ino": claimed_stub_stats[_normalize_path_key(rp)][1],
                            }
                            if claimed_stub_stats.get(_normalize_path_key(rp)) is not None
                            else {}
                        ),
                    }
                    for rp in newly_claimed_stubs
                ],
                staged_temp_paths=[str(sp) for sp in preassigned_staged_paths.values()],
                strict=True,
            )
        # 3. Write SDR image if requested
        if needs_sdr:
            sdr_ext = next((k for k in reserved_paths if k not in (".exr", ".jxr")), ".png")
            png_target = reserved_paths[sdr_ext]
            sdr_was_preexisting = _normalize_path_key(png_target) in pre_existing_keys
            stage_png = use_staged_commit
            write_target_png = _staged_path_for(png_target) if stage_png else png_target
            if stage_png:
                staged_replacements.append((write_target_png, png_target))

            _, png_rec = write_sdr_png_atomic(
                sdr_image_obj,
                write_target_png,
                allow_overwrite=True,
                cancel_check=cancel_check,
            )
            if stage_png:
                png_rec = ExportVariantRecord(
                    variant_role=png_rec.variant_role,
                    file_path=str(png_target),
                    format_name=png_rec.format_name,
                    width=png_rec.width,
                    height=png_rec.height,
                    pixel_precision=png_rec.pixel_precision,
                    file_size_bytes=png_rec.file_size_bytes,
                    sha256_hex=png_rec.sha256_hex,
                )
            else:
                sdr_saved_path = png_target
            variants.append(png_rec)

        # 4A. Write HDR OpenEXR (.exr) if requested
        if needs_exr:
            assert hdr_doc is not None and composited_scrgb is not None
            exr_target = reserved_paths[".exr"]
            hdr_was_preexisting = _normalize_path_key(exr_target) in pre_existing_keys
            if simulate_second_write_failure is not None:
                simulate_second_write_failure(exr_target)

            extra_meta = {
                "prismwakeMonitor": hdr_doc.crop_metadata.monitor_device_name,
                "prismwakeCropRect": (
                    f"{hdr_doc.crop_metadata.crop_x},{hdr_doc.crop_metadata.crop_y},"
                    f"{hdr_doc.crop_metadata.crop_width},{hdr_doc.crop_metadata.crop_height}"
                ),
                "prismwakeToneMapMode": hdr_doc.tone_map_params.mode,
            }
            stage_exr = use_staged_commit
            write_target_exr = _staged_path_for(exr_target) if stage_exr else exr_target
            if stage_exr:
                staged_replacements.append((write_target_exr, exr_target))

            _, decoded_exr = write_openexr_atomic(
                composited_scrgb,
                write_target_exr,
                is_hdr_surface=True,
                pixel_type=exr_pixel_type,
                compression=exr_compression,
                white_scale=hdr_doc.tone_map_params.white_scale,
                capture_id=hdr_doc.capture_id,
                extra_metadata=extra_meta,
                allow_overwrite=True,
                verify_after_write=True,
                cancel_check=cancel_check,
            )
            if not stage_exr:
                hdr_exr_saved_path = exr_target
            exr_rec = ExportVariantRecord(
                variant_role="hdr_exr",
                file_path=str(exr_target),
                format_name="EXR",
                width=decoded_exr.width,
                height=decoded_exr.height,
                pixel_precision="float16" if decoded_exr.pixel_type == "HALF" else "float32",
                file_size_bytes=decoded_exr.file_size_bytes,
                sha256_hex=decoded_exr.sha256_hex,
            )
            variants.append(exr_rec)

        # 4B. Write HDR JPEG XR (.jxr) if requested
        if needs_jxr:
            assert hdr_doc is not None and composited_scrgb is not None
            jxr_target = reserved_paths[".jxr"]
            hdr_was_preexisting = _normalize_path_key(jxr_target) in pre_existing_keys
            if simulate_second_write_failure is not None:
                simulate_second_write_failure(jxr_target)

            extra_meta_jxr = {
                "prismwakeMonitor": hdr_doc.crop_metadata.monitor_device_name,
                "prismwakeCropRect": (
                    f"{hdr_doc.crop_metadata.crop_x},{hdr_doc.crop_metadata.crop_y},"
                    f"{hdr_doc.crop_metadata.crop_width},{hdr_doc.crop_metadata.crop_height}"
                ),
                "prismwakeToneMapMode": hdr_doc.tone_map_params.mode,
            }
            stage_jxr = use_staged_commit
            write_target_jxr = _staged_path_for(jxr_target) if stage_jxr else jxr_target
            if stage_jxr:
                staged_replacements.append((write_target_jxr, jxr_target))

            _, decoded_jxr = write_jxr_atomic(
                composited_scrgb,
                write_target_jxr,
                is_hdr_surface=True,
                pixel_type=jxr_pixel_type,
                white_scale=hdr_doc.tone_map_params.white_scale,
                capture_id=hdr_doc.capture_id,
                extra_metadata=extra_meta_jxr,
                allow_overwrite=True,
                verify_after_write=True,
                backend=jxr_backend,
                allow_mock_test_backend=allow_mock_test_backend,
                cancel_check=cancel_check,
            )
            if not stage_jxr:
                hdr_jxr_saved_path = jxr_target
            jxr_rec = ExportVariantRecord(
                variant_role="hdr_jxr",
                file_path=str(jxr_target),
                format_name="JXR",
                width=decoded_jxr.width,
                height=decoded_jxr.height,
                pixel_precision=decoded_jxr.pixel_precision,
                file_size_bytes=decoded_jxr.file_size_bytes,
                sha256_hex=decoded_jxr.sha256_hex,
            )
            variants.append(jxr_rec)

        # 5. All requested variants succeeded and passed verification!
        #    Perform transactional commit across all staged replacements with pre-existing
        #    file backups (.rollback_bak) so if a later os.replace(staged_p, final_p) raises
        #    OSError, all earlier replacements in the pair are rolled back byte-for-byte.
        commit_backups: Dict[str, Tuple[Path, Path, str, int]] = {}
        staged_hashes: Dict[str, Tuple[str, int]] = {}
        committed_finals: List[Tuple[Path, bool]] = []
        committed_final_keys: set = set()
        retained_backup_keys: set = set()
        forward_conflict_paths: Dict[str, Tuple[Path, str]] = {}
        commit_succeeded = False
        if staged_replacements:
            try:
                planned_backups_meta: List[Dict[str, Any]] = []
                planned_new_meta: List[Dict[str, Any]] = []
                for staged_p, final_p in staged_replacements:
                    fkey = _normalize_path_key(final_p)
                    st_info = _hash_file_sha256_and_size(staged_p)
                    if st_info is not None:
                        staged_hashes[fkey] = st_info
                    if fkey in pre_existing_keys:
                        # Verify destination still matches the approved baseline snapshotted at
                        # approval/reservation BEFORE backing it up or publishing anything.
                        try:
                            _verify_destination_before_forward_publish(
                                final_p,
                                was_preexisting=True,
                                expected_original_identity=approved_baseline_identities.get(fkey),
                            )
                        except ExportDestinationOwnershipConflictError as pre_exc:
                            forward_conflict_paths[fkey] = (final_p, str(pre_exc))
                            destination_ownership[str(final_p)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                            raise
                        orig_bytes = final_p.read_bytes()
                        bak_p = final_p.parent / (
                            f".{final_p.name}.rollback_bak.{os.getpid()}.{threading.get_ident()}.{time.perf_counter_ns()}.{secrets.token_hex(3)}"
                        )
                        orig_sha, orig_sz = _write_bytes_exclusive_verified(bak_p, orig_bytes)
                        exp_base = approved_baseline_identities.get(fkey)
                        if exp_base is not None and (orig_sha, orig_sz) != exp_base:
                            try:
                                bak_p.unlink(missing_ok=True)
                            except OSError:
                                pass
                            conflict_msg = (
                                f"Destination '{final_p.name}' changed concurrently while creating rollback backup."
                            )
                            forward_conflict_paths[fkey] = (final_p, conflict_msg)
                            destination_ownership[str(final_p)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                            raise ExportDestinationOwnershipConflictError(conflict_msg)
                        commit_backups[fkey] = (final_p, bak_p, orig_sha, orig_sz)
                        planned_backups_meta.append({
                            "final_path": str(final_p),
                            "backup_path": str(bak_p),
                            "sha256": orig_sha,
                            "size": orig_sz,
                            "staged_sha256": st_info[0] if st_info else "",
                            "staged_size": st_info[1] if st_info else -1,
                        })
                    else:
                        _stub_st_m = claimed_stub_stats.get(fkey)
                        planned_new_meta.append({
                            "final_path": str(final_p),
                            "staged_sha256": st_info[0] if st_info else "",
                            "staged_size": st_info[1] if st_info else -1,
                            "allow_empty_stub": fkey in stub_keys_set,
                            **(
                                {"stub_dev": _stub_st_m[0], "stub_ino": _stub_st_m[1]}
                                if _stub_st_m is not None
                                else {}
                            ),
                        })

                if len(staged_replacements) > 1 or planned_backups_meta or commit_intent_record_path is not None:
                    intent_dir = staged_replacements[0][1].parent
                    commit_intent_record_path = _write_export_rollback_recovery_record(
                        intent_dir,
                        eff_tx_id,
                        failed_restores=[],
                        unremoved_new_outputs=[],
                        affected_destinations=[fp for _sp, fp in staged_replacements],
                        cause_error="in_progress_commit",
                        state="committing",
                        planned_backups=planned_backups_meta,
                        planned_new_outputs=planned_new_meta,
                        staged_temp_paths=[str(sp) for sp, _fp in staged_replacements],
                        strict=True,
                    )

                for commit_idx, (staged_p, final_p) in enumerate(staged_replacements):
                    if commit_phase_hook is not None:
                        commit_phase_hook(commit_idx, staged_p, final_p)
                    if cancel_check is not None and cancel_check():
                        raise InterruptedError(
                            f"Export cancelled during multi-file commit before replacing '{final_p.name}'; rolling back."
                        )
                    if simulate_commit_replace_failure is not None:
                        simulate_commit_replace_failure(staged_p, final_p, commit_idx)
                    fkey = _normalize_path_key(final_p)
                    was_pre = fkey in commit_backups
                    try:
                        if was_pre:
                            _fp_b, _bak_b, _orig_sha_b, _orig_sz_b = commit_backups[fkey]
                            _verify_destination_before_forward_publish(
                                final_p,
                                was_preexisting=True,
                                expected_original_identity=(_orig_sha_b, _orig_sz_b),
                            )
                        else:
                            _verify_destination_before_forward_publish(
                                final_p,
                                was_preexisting=False,
                                expected_stub_stat=claimed_stub_stats.get(fkey),
                            )
                    except ExportDestinationOwnershipConflictError as fwd_exc:
                        forward_conflict_paths[fkey] = (final_p, str(fwd_exc))
                        destination_ownership[str(final_p)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                        raise
                    os.replace(str(staged_p), str(final_p))
                    # Record replacement IMMEDIATELY before fsync so rollback knows even if fsync raises
                    committed_finals.append((final_p, was_pre))
                    committed_final_keys.add(fkey)
                    destination_ownership[str(final_p)] = DestinationOwnershipState.PUBLISHED_BY_THIS_OP
                    _fsync_dir_checked(final_p.parent)

                # Verify all committed outputs on disk match their staged hashes
                committed_outputs_meta: List[Dict[str, Any]] = []
                for _sp, final_p in staged_replacements:
                    fkey = _normalize_path_key(final_p)
                    exp_pair = staged_hashes.get(fkey)
                    live_pair = _hash_file_sha256_and_size(final_p)
                    if live_pair is None or (exp_pair is not None and live_pair != exp_pair):
                        raise OSError(
                            f"Post-replace verification failed for committed output '{final_p}'."
                        )
                    destination_ownership[str(final_p)] = DestinationOwnershipState.COMMITTED
                    committed_outputs_meta.append({
                        "final_path": str(final_p),
                        "sha256": live_pair[0],
                        "size": live_pair[1],
                        "ownership_state": DestinationOwnershipState.COMMITTED,
                    })

                # Durable commit boundary (Invariant 1 & Finding 3):
                # Mark state="committed" BEFORE deleting backups/record or returning ok=True.
                # If directory fsync raises a real I/O error AFTER state="committed" is already
                # visible on disk, DO NOT roll back and DO NOT falsely claim verified durability:
                # retain the committed record and surface commit_durability_uncertain=True.
                if commit_intent_record_path is not None:
                    commit_intent_record_path, _c_synced, _c_sync_err = _write_export_recovery_record_detailed(
                        commit_intent_record_path.parent,
                        eff_tx_id,
                        failed_restores=[],
                        unremoved_new_outputs=[],
                        affected_destinations=[fp for _sp, fp in staged_replacements],
                        cause_error="",
                        state="committed",
                        planned_backups=[],
                        planned_new_outputs=[],
                        staged_temp_paths=[str(sp) for sp, _fp in staged_replacements],
                        committed_outputs=committed_outputs_meta,
                        remaining_backups=planned_backups_meta,
                        destination_ownership=destination_ownership,
                        strict=True,
                        allow_post_replace_sync_uncertain=True,
                    )
                    if _c_sync_err and not _c_sync_err.startswith(("windows_dir_fsync_unsupported", "dir_fsync_unsupported:", "dir_open_unsupported:")):
                        commit_durability_uncertain = True
                        durability_sync_verified = False
                        durability_sync_error = _c_sync_err
                        keep_recovery_record = True
                        pending_cleanup_record_path = commit_intent_record_path
                        # Best-effort mark durability_sync_pending on the visible committed record
                        _write_export_recovery_record_detailed(
                            commit_intent_record_path.parent,
                            eff_tx_id,
                            failed_restores=[],
                            unremoved_new_outputs=[],
                            affected_destinations=[fp for _sp, fp in staged_replacements],
                            cause_error="",
                            state="committed",
                            planned_backups=[],
                            planned_new_outputs=[],
                            staged_temp_paths=[str(sp) for sp, _fp in staged_replacements],
                            committed_outputs=committed_outputs_meta,
                            remaining_backups=planned_backups_meta,
                            destination_ownership=destination_ownership,
                            durability_sync_pending=True,
                            durability_sync_error=_c_sync_err,
                            strict=False,
                            allow_post_replace_sync_uncertain=True,
                        )
                    elif not _c_synced:
                        durability_sync_verified = False
                        durability_sync_error = _c_sync_err
                commit_succeeded = True
            except BaseException as commit_exc:
                # Roll back ONLY destinations actually changed by this commit.
                # Untouched pre-existing destinations are never rewritten.
                # Verified backups are retained whenever restoration fails or is unverified.
                rollback_ok = True
                affected_destinations: List[Path] = []
                rollback_failed_destinations: List[Path] = []
                skipped_user_modified_destinations: List[Path] = []
                retained_rollback_backups: Dict[str, Path] = {}
                failed_restore_records: List[Dict[str, Any]] = []
                unremoved_new_outputs: List[Dict[str, Any]] = []
                seen_new_keys: set = set()

                # Account for any os.replace that succeeded on disk before a helper raised
                for _sp_chk, _fp_chk in staged_replacements:
                    _fk_chk = _normalize_path_key(_fp_chk)
                    if _fk_chk in committed_final_keys:
                        continue
                    _st_exp = staged_hashes.get(_fk_chk)
                    _lv_chk = _hash_file_sha256_and_size(_fp_chk)
                    if _st_exp is not None and _lv_chk == _st_exp:
                        committed_finals.append((_fp_chk, _fk_chk in commit_backups))
                        committed_final_keys.add(_fk_chk)

                for final_p, was_pre in reversed(committed_finals):
                    fkey = _normalize_path_key(final_p)
                    affected_destinations.append(final_p)
                    _st_pair = staged_hashes.get(fkey)
                    if was_pre and fkey in commit_backups:
                        _fp, bak_p, orig_sha, orig_sz = commit_backups[fkey]
                        live_info = _hash_file_sha256_and_size(final_p)
                        if live_info is not None and live_info == (orig_sha, orig_sz):
                            destination_ownership[str(final_p)] = DestinationOwnershipState.RESTORED
                            continue
                        if _st_pair is None or (live_info is not None and live_info != _st_pair):
                            # Ownership lost or uncertain: another writer replaced the published file.
                            # NEVER overwrite live bytes with the old backup; preserve live file & backup.
                            rollback_ok = False
                            rollback_failed_destinations.append(final_p)
                            skipped_user_modified_destinations.append(final_p)
                            retained_backup_keys.add(fkey)
                            if bak_p.exists():
                                retained_rollback_backups[str(final_p)] = bak_p
                            destination_ownership[str(final_p)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                            failed_restore_records.append({
                                "final_path": str(final_p),
                                "backup_path": str(bak_p),
                                "sha256": orig_sha,
                                "size": orig_sz,
                                "staged_sha256": _st_pair[0] if _st_pair else "",
                                "staged_size": _st_pair[1] if _st_pair else -1,
                                "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                                "user_modified": True,
                                "missing_ownership_evidence": (_st_pair is None),
                                "error": (
                                    f"Ownership conflict on '{final_p.name}': live file was modified by "
                                    "another writer after publish; live bytes and prior backup preserved."
                                ),
                            })
                            continue
                        try:
                            _restore_file_from_verified_backup(
                                final_p,
                                bak_p,
                                orig_sha,
                                orig_sz,
                                require_live_identity=_st_pair,
                                allow_missing_live=True,
                            )
                            destination_ownership[str(final_p)] = DestinationOwnershipState.RESTORED
                        except ExportDestinationOwnershipConflictError as own_exc:
                            rollback_ok = False
                            rollback_failed_destinations.append(final_p)
                            skipped_user_modified_destinations.append(final_p)
                            retained_backup_keys.add(fkey)
                            if bak_p.exists():
                                retained_rollback_backups[str(final_p)] = bak_p
                            destination_ownership[str(final_p)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                            failed_restore_records.append({
                                "final_path": str(final_p),
                                "backup_path": str(bak_p),
                                "sha256": orig_sha,
                                "size": orig_sz,
                                "staged_sha256": _st_pair[0] if _st_pair else "",
                                "staged_size": _st_pair[1] if _st_pair else -1,
                                "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                                "user_modified": True,
                                "error": f"{type(own_exc).__name__}: {own_exc}",
                            })
                        except BaseException as rb_exc:
                            rollback_ok = False
                            rollback_failed_destinations.append(final_p)
                            retained_backup_keys.add(fkey)
                            if bak_p.exists():
                                retained_rollback_backups[str(final_p)] = bak_p
                            failed_restore_records.append({
                                "final_path": str(final_p),
                                "backup_path": str(bak_p),
                                "sha256": orig_sha,
                                "size": orig_sz,
                                "staged_sha256": _st_pair[0] if _st_pair else "",
                                "staged_size": _st_pair[1] if _st_pair else -1,
                                "error": f"{type(rb_exc).__name__}: {rb_exc}",
                            })
                    else:
                        seen_new_keys.add(fkey)
                        auth_ids: List[Tuple[str, int]] = []
                        if _st_pair is not None and _st_pair[1] > 0:
                            auth_ids.append(_st_pair)
                        _exp_stub_cf = claimed_stub_stats.get(fkey)
                        _exp_di_cf = (_exp_stub_cf[0], _exp_stub_cf[1]) if _exp_stub_cf is not None else None
                        try:
                            _safe_unlink_owned_export_output(
                                final_p,
                                authorized_identities=auth_ids,
                                expected_stub_dev_ino=_exp_di_cf,
                            )
                        except ExportDestinationOwnershipConflictError:
                            rollback_ok = False
                            rollback_failed_destinations.append(final_p)
                            skipped_user_modified_destinations.append(final_p)
                            destination_ownership[str(final_p)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                            unremoved_new_outputs.append({
                                "final_path": str(final_p),
                                "staged_sha256": _st_pair[0] if _st_pair else "",
                                "staged_size": _st_pair[1] if _st_pair else -1,
                                "allow_empty_stub": fkey in stub_keys_set,
                                **({"stub_dev": _exp_di_cf[0], "stub_ino": _exp_di_cf[1]} if _exp_di_cf is not None else {}),
                                "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                                "user_modified": True,
                                "missing_ownership_evidence": (not auth_ids and _exp_di_cf is None),
                            })
                        except BaseException:
                            rollback_ok = False
                            rollback_failed_destinations.append(final_p)
                            unremoved_new_outputs.append({
                                "final_path": str(final_p),
                                "staged_sha256": _st_pair[0] if _st_pair else "",
                                "staged_size": _st_pair[1] if _st_pair else -1,
                                "allow_empty_stub": fkey in stub_keys_set,
                                **({"stub_dev": _exp_di_cf[0], "stub_ino": _exp_di_cf[1]} if _exp_di_cf is not None else {}),
                            })

                # Also remove any newly created companion file that was not pre-existing,
                # ONLY after verifying live bytes still belong to this export.
                for new_p in (sdr_saved_path, hdr_exr_saved_path, hdr_jxr_saved_path):
                    if new_p is None:
                        continue
                    nkey = _normalize_path_key(new_p)
                    if nkey in commit_backups or nkey in pre_existing_keys or nkey in seen_new_keys:
                        continue
                    seen_new_keys.add(nkey)
                    _st_pair2 = staged_hashes.get(nkey)
                    if _st_pair2 is None:
                        for _vr in variants:
                            if _vr.file_path == str(new_p) and _vr.sha256_hex:
                                _st_pair2 = (_vr.sha256_hex, int(_vr.file_size_bytes))
                                break
                    auth_ids2: List[Tuple[str, int]] = []
                    if _st_pair2 is not None and _st_pair2[1] > 0:
                        auth_ids2.append(_st_pair2)
                    _exp_stub2 = claimed_stub_stats.get(nkey)
                    _exp_di2 = (_exp_stub2[0], _exp_stub2[1]) if _exp_stub2 is not None else None
                    try:
                        if new_p.exists():
                            affected_destinations.append(new_p)
                            _safe_unlink_owned_export_output(
                                new_p,
                                authorized_identities=auth_ids2,
                                expected_stub_dev_ino=_exp_di2,
                            )
                    except ExportDestinationOwnershipConflictError:
                        rollback_ok = False
                        rollback_failed_destinations.append(new_p)
                        skipped_user_modified_destinations.append(new_p)
                        destination_ownership[str(new_p)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                        unremoved_new_outputs.append({
                            "final_path": str(new_p),
                            "staged_sha256": _st_pair2[0] if _st_pair2 else "",
                            "staged_size": _st_pair2[1] if _st_pair2 else -1,
                            "allow_empty_stub": nkey in stub_keys_set,
                            **({"stub_dev": _exp_di2[0], "stub_ino": _exp_di2[1]} if _exp_di2 is not None else {}),
                            "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                            "user_modified": True,
                            "missing_ownership_evidence": (not auth_ids2 and _exp_di2 is None),
                        })
                    except BaseException:
                        rollback_ok = False
                        rollback_failed_destinations.append(new_p)
                        unremoved_new_outputs.append({
                            "final_path": str(new_p),
                            "staged_sha256": _st_pair2[0] if _st_pair2 else "",
                            "staged_size": _st_pair2[1] if _st_pair2 else -1,
                            "allow_empty_stub": nkey in stub_keys_set,
                            **({"stub_dev": _exp_di2[0], "stub_ino": _exp_di2[1]} if _exp_di2 is not None else {}),
                        })

                # Verify untouched pre-existing destinations still match their original hashes;
                # if any diverged (modified by another writer before this export replaced it),
                # NEVER claim ownership or overwrite it — preserve live bytes as an explicit
                # conflict and retain its prior backup for user inspection.
                for fkey, (final_p, bak_p, orig_sha, orig_sz) in commit_backups.items():
                    if fkey in committed_final_keys:
                        continue
                    try:
                        if not final_p.is_file():
                            raise FileNotFoundError(f"Untouched destination missing: {final_p}")
                        cur_sha, cur_sz = _sha256_and_size(final_p)
                        if cur_sha != orig_sha or cur_sz != orig_sz:
                            raise OSError(f"Untouched destination hash diverged: {final_p}")
                    except BaseException as unt_exc:
                        rollback_ok = False
                        rollback_failed_destinations.append(final_p)
                        retained_backup_keys.add(fkey)
                        if bak_p.exists():
                            retained_rollback_backups[str(final_p)] = bak_p
                        _st_pair_unt = staged_hashes.get(fkey)
                        is_missing = isinstance(unt_exc, FileNotFoundError)
                        if not is_missing:
                            skipped_user_modified_destinations.append(final_p)
                        own_st = (
                            DestinationOwnershipState.UNTOUCHED
                            if is_missing
                            else DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                        )
                        destination_ownership[str(final_p)] = own_st
                        failed_restore_records.append({
                            "final_path": str(final_p),
                            "backup_path": str(bak_p),
                            "sha256": orig_sha,
                            "size": orig_sz,
                            "staged_sha256": _st_pair_unt[0] if _st_pair_unt else "",
                            "staged_size": _st_pair_unt[1] if _st_pair_unt else -1,
                            "ownership_state": own_st,
                            "untouched_diverged": not is_missing,
                            "user_modified": not is_missing,
                            "error": f"{type(unt_exc).__name__}: {unt_exc}",
                        })

                # Record any forward-publish ownership conflicts on destinations not already tracked
                # in `commit_backups` (e.g. newly claimed reservation stubs replaced by another writer,
                # or pre-existing files that diverged during staging before backup creation).
                for cf_key, (cf_path, cf_reason) in forward_conflict_paths.items():
                    if cf_key in commit_backups:
                        continue
                    seen_new_keys.add(cf_key)
                    rollback_ok = False
                    if cf_path not in affected_destinations:
                        affected_destinations.append(cf_path)
                    if cf_path not in rollback_failed_destinations:
                        rollback_failed_destinations.append(cf_path)
                    if cf_path not in skipped_user_modified_destinations:
                        skipped_user_modified_destinations.append(cf_path)
                    destination_ownership[str(cf_path)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                    _st_cf = staged_hashes.get(cf_key)
                    unremoved_new_outputs.append({
                        "final_path": str(cf_path),
                        "staged_sha256": _st_cf[0] if _st_cf else "",
                        "staged_size": _st_cf[1] if _st_cf else -1,
                        "allow_empty_stub": False,
                        "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                        "user_modified": True,
                        "forward_publish_conflict": True,
                        "error": cf_reason,
                    })

                remaining_rb_staged: List[str] = []
                for staged_p, _final_p in staged_replacements:
                    try:
                        if staged_p.exists():
                            staged_p.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if staged_p.exists():
                        rollback_ok = False
                        remaining_rb_staged.append(str(staged_p))

                for rp in newly_claimed_stubs:
                    rkey = _normalize_path_key(rp)
                    if rkey in seen_new_keys:
                        continue
                    _exp_stub = claimed_stub_stats.get(rkey)
                    _exp_di_s = (_exp_stub[0], _exp_stub[1]) if _exp_stub is not None else None
                    try:
                        if rp.exists():
                            _safe_unlink_owned_export_output(
                                rp,
                                authorized_identities=[],
                                expected_stub_dev_ino=_exp_di_s,
                            )
                    except ExportDestinationOwnershipConflictError:
                        # Another writer replaced our reservation stub (even with a 0-byte open file).
                        # Preserve it untouched and record the ownership conflict.
                        rollback_ok = False
                        if rp not in affected_destinations:
                            affected_destinations.append(rp)
                        if rp not in rollback_failed_destinations:
                            rollback_failed_destinations.append(rp)
                        if rp not in skipped_user_modified_destinations:
                            skipped_user_modified_destinations.append(rp)
                        destination_ownership[str(rp)] = DestinationOwnershipState.CHANGED_BY_OTHER_WRITER
                        unremoved_new_outputs.append({
                            "final_path": str(rp),
                            "staged_sha256": _EMPTY_FILE_SHA256,
                            "staged_size": 0,
                            "is_reservation_stub": True,
                            **({"stub_dev": _exp_di_s[0], "stub_ino": _exp_di_s[1]} if _exp_di_s is not None else {}),
                            "ownership_state": DestinationOwnershipState.CHANGED_BY_OTHER_WRITER,
                            "user_modified": True,
                        })
                        continue
                    except OSError:
                        pass
                    _cur_st_after = _stat_identity(rp)
                    if (
                        _cur_st_after is not None
                        and _cur_st_after[2] == 0
                        and _exp_di_s is not None
                        and (_cur_st_after[0], _cur_st_after[1]) == _exp_di_s
                    ):
                        rollback_ok = False
                        unremoved_new_outputs.append({
                            "final_path": str(rp),
                            "staged_sha256": _EMPTY_FILE_SHA256,
                            "staged_size": 0,
                            "is_reservation_stub": True,
                            "stub_dev": _exp_di_s[0],
                            "stub_ino": _exp_di_s[1],
                        })

                recovery_record_path: Optional[Path] = None
                if not rollback_ok:
                    keep_recovery_record = True
                    rec_dir = next(iter(reserved_paths.values())).parent if reserved_paths else Path(save_dir).expanduser()
                    recovery_record_path = _write_export_rollback_recovery_record(
                        rec_dir,
                        eff_tx_id,
                        failed_restores=failed_restore_records,
                        unremoved_new_outputs=unremoved_new_outputs,
                        affected_destinations=affected_destinations,
                        cause_error=f"{type(commit_exc).__name__}: {commit_exc}",
                        state="rollback_failed",
                        staged_temp_paths=remaining_rb_staged,
                        destination_ownership=destination_ownership,
                    )
                    # Invariant 5: if writing rollback_failed failed, retain the earlier
                    # durable committing record on disk rather than losing recovery state.
                    if recovery_record_path is None and commit_intent_record_path is not None and commit_intent_record_path.exists():
                        recovery_record_path = commit_intent_record_path

                is_cancel = isinstance(commit_exc, InterruptedError)
                if is_cancel and rollback_ok:
                    raise commit_exc

                return DualExportResult(
                    ok=False,
                    export_format=norm_fmt,
                    capture_id=cap_id,
                    shared_basename=stem,
                    sdr_png_path=None,
                    hdr_exr_path=None,
                    hdr_jxr_path=None,
                    decoded_exr=None,
                    decoded_jxr=None,
                    variants=[],
                    partial_failure=True,
                    rollback_succeeded=rollback_ok,
                    cancelled=is_cancel,
                    failed_stage="commit_replace" if rollback_ok else "commit_rollback_failed",
                    export_transaction_id=eff_tx_id,
                    lifecycle_state=ExportLifecycleState.FAILED,
                    affected_destinations=affected_destinations,
                    rollback_failed_destinations=rollback_failed_destinations,
                    retained_rollback_backups=retained_rollback_backups,
                    rollback_recovery_record_path=recovery_record_path,
                    destination_ownership=destination_ownership,
                    skipped_user_modified_destinations=skipped_user_modified_destinations,
                    error_message=(
                        (
                            f"Export cancelled during commit ({commit_exc}); "
                            if is_cancel
                            else f"Dual-export commit failed ({type(commit_exc).__name__}: {commit_exc}); "
                        )
                        + (
                            "all modified pre-existing destination files were rolled back byte-for-byte."
                            if rollback_ok
                            else (
                                (
                                    f"CONFLICT: {len(skipped_user_modified_destinations)} destination file(s) "
                                    "were modified by another writer and preserved untouched; "
                                    if skipped_user_modified_destinations
                                    else "CRITICAL: rollback of one or more modified destination files failed; "
                                )
                                + f"verified backup(s) retained ({len(retained_rollback_backups)})"
                                + (
                                    f" with recovery record '{recovery_record_path.name}'."
                                    if recovery_record_path is not None
                                    else "."
                                )
                            )
                        )
                    ),
                )
            finally:
                remaining_post_commit_baks: List[Dict[str, Any]] = []
                for fkey, (fp_bak, bak_p, orig_sha, orig_sz) in commit_backups.items():
                    if (not commit_succeeded and fkey in retained_backup_keys) or commit_durability_uncertain:
                        if commit_durability_uncertain and bak_p.exists():
                            remaining_cleanup_files.append(bak_p)
                        continue
                    try:
                        if bak_p.exists():
                            bak_p.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if bak_p.exists():
                        remaining_cleanup_files.append(bak_p)
                        remaining_post_commit_baks.append({
                            "final_path": str(fp_bak),
                            "backup_path": str(bak_p),
                            "sha256": orig_sha,
                            "size": orig_sz,
                        })
                if commit_intent_record_path is not None and not keep_recovery_record:
                    if commit_succeeded and remaining_post_commit_baks:
                        # Retain state="committed" record tracking remaining locked backups
                        _write_export_rollback_recovery_record(
                            commit_intent_record_path.parent,
                            eff_tx_id,
                            failed_restores=[],
                            unremoved_new_outputs=[],
                            affected_destinations=[fp for _sp, fp in staged_replacements],
                            cause_error="",
                            state="committed",
                            planned_backups=[],
                            planned_new_outputs=[],
                            staged_temp_paths=[],
                            committed_outputs=[
                                {
                                    "final_path": str(fp),
                                    "sha256": staged_hashes.get(_normalize_path_key(fp), ("", -1))[0],
                                    "size": staged_hashes.get(_normalize_path_key(fp), ("", -1))[1],
                                }
                                for _sp, fp in staged_replacements
                            ],
                            remaining_backups=remaining_post_commit_baks,
                            strict=False,
                        )
                        pending_cleanup_record_path = commit_intent_record_path
                    elif not remaining_post_commit_baks:
                        try:
                            if commit_intent_record_path.exists():
                                commit_intent_record_path.unlink(missing_ok=True)
                                _fsync_dir_best_effort(commit_intent_record_path.parent)
                        except OSError:
                            pass
                        if commit_intent_record_path.exists():
                            remaining_cleanup_files.append(commit_intent_record_path)
                            if commit_succeeded:
                                pending_cleanup_record_path = commit_intent_record_path

        if needs_sdr:
            sdr_ext = next((k for k in reserved_paths if k not in (".exr", ".jxr")), ".png")
            sdr_saved_path = reserved_paths[sdr_ext]
        if needs_exr:
            hdr_exr_saved_path = reserved_paths[".exr"]
        if needs_jxr:
            hdr_jxr_saved_path = reserved_paths[".jxr"]

        if hdr_doc is not None:
            for v_rec in variants:
                hdr_doc.record_export_variant(v_rec)

        return DualExportResult(
            ok=(not commit_durability_uncertain),
            export_format=norm_fmt,
            capture_id=cap_id,
            shared_basename=stem,
            sdr_png_path=sdr_saved_path,
            hdr_exr_path=hdr_exr_saved_path,
            hdr_jxr_path=hdr_jxr_saved_path,
            decoded_exr=decoded_exr,
            decoded_jxr=decoded_jxr,
            variants=variants,
            partial_failure=False,
            failed_stage="commit_durability_sync" if commit_durability_uncertain else "",
            error_message=(
                f"Export files are published on disk, but directory durability sync failed ({durability_sync_error}); "
                "committed outputs were preserved and a recovery cleanup record was retained for sync retry."
                if commit_durability_uncertain
                else ""
            ),
            frozen_annotations_snapshot=(
                HdrCaptureDocument.serialize_annotations_snapshot(annotations)
                if annotations is not None
                else (copy.deepcopy(hdr_doc.annotations_snapshot) if hdr_doc is not None else [])
            ),
            frozen_tone_map_params=(
                hdr_doc.tone_map_params.clamped() if hdr_doc is not None else None
            ),
            frozen_annotation_white_nits=float(
                annotation_white_nits
                if annotation_white_nits is not None
                else (hdr_doc.annotation_reference_white_nits if hdr_doc is not None else 203.0)
            ),
            files_committed=True,
            export_transaction_id=eff_tx_id,
            lifecycle_state=(
                ExportLifecycleState.COMMITTED_SYNC_UNCERTAIN
                if commit_durability_uncertain
                else ExportLifecycleState.FILES_COMMITTED
            ),
            pending_cleanup_record_path=pending_cleanup_record_path,
            remaining_cleanup_files=remaining_cleanup_files,
            commit_durability_uncertain=commit_durability_uncertain,
            durability_sync_verified=durability_sync_verified,
            durability_sync_error=durability_sync_error,
            destination_ownership=destination_ownership,
        )

    except BaseException as exc:
        staged_all_cleaned = True
        for staged_p, _final_p in staged_replacements:
            try:
                if staged_p.exists():
                    staged_p.unlink()
            except OSError:
                staged_all_cleaned = False
            if staged_p.exists():
                staged_all_cleaned = False

        if isinstance(exc, InterruptedError):
            stubs_all_cleaned = True
            for partial_p in (sdr_saved_path, hdr_exr_saved_path, hdr_jxr_saved_path):
                if partial_p is not None and _normalize_path_key(partial_p) not in pre_existing_keys:
                    pkey = _normalize_path_key(partial_p)
                    auth_p: List[Tuple[str, int]] = []
                    for _vr in variants:
                        if _vr.file_path == str(partial_p) and _vr.sha256_hex and int(_vr.file_size_bytes) > 0:
                            auth_p.append((_vr.sha256_hex, int(_vr.file_size_bytes)))
                            break
                    _exp_st_p = claimed_stub_stats.get(pkey)
                    _exp_di_p = (_exp_st_p[0], _exp_st_p[1]) if _exp_st_p is not None else None
                    try:
                        if partial_p.exists():
                            _safe_unlink_owned_export_output(
                                partial_p,
                                authorized_identities=auth_p,
                                expected_stub_dev_ino=_exp_di_p,
                            )
                    except (OSError, ExportDestinationOwnershipConflictError):
                        stubs_all_cleaned = False
            for rp in newly_claimed_stubs:
                rkey = _normalize_path_key(rp)
                if rkey not in pre_existing_keys:
                    _exp_st_r = claimed_stub_stats.get(rkey)
                    _exp_di_r = (_exp_st_r[0], _exp_st_r[1]) if _exp_st_r is not None else None
                    try:
                        if rp.exists():
                            _safe_unlink_owned_export_output(
                                rp,
                                authorized_identities=[],
                                expected_stub_dev_ino=_exp_di_r,
                            )
                    except (OSError, ExportDestinationOwnershipConflictError):
                        stubs_all_cleaned = False
            if commit_intent_record_path is not None and not keep_recovery_record and stubs_all_cleaned and staged_all_cleaned:
                try:
                    if commit_intent_record_path.exists():
                        commit_intent_record_path.unlink(missing_ok=True)
                        _fsync_dir_best_effort(commit_intent_record_path.parent)
                except OSError:
                    pass
            raise

        stubs_all_cleaned = True
        for rp in newly_claimed_stubs:
            rkey = _normalize_path_key(rp)
            _exp_st_g = claimed_stub_stats.get(rkey)
            _exp_di_g = (_exp_st_g[0], _exp_st_g[1]) if _exp_st_g is not None else None
            try:
                if rp.exists():
                    _safe_unlink_owned_export_output(
                        rp,
                        authorized_identities=[],
                        expected_stub_dev_ino=_exp_di_g,
                    )
            except (OSError, ExportDestinationOwnershipConflictError):
                stubs_all_cleaned = False
        if commit_intent_record_path is not None and not keep_recovery_record and stubs_all_cleaned and staged_all_cleaned:
            try:
                if commit_intent_record_path.exists():
                    commit_intent_record_path.unlink(missing_ok=True)
                    _fsync_dir_best_effort(commit_intent_record_path.parent)
            except OSError:
                pass

        hdr_label = "HDR JPEG XR (.jxr)" if needs_jxr else "HDR OpenEXR (.exr)"
        any_hdr_saved = hdr_exr_saved_path or hdr_jxr_saved_path
        if is_dual_fmt and (sdr_saved_path is not None or any_hdr_saved is not None):
            if hdr_doc is not None:
                for v_rec in variants:
                    if v_rec.file_path in (
                        str(sdr_saved_path),
                        str(hdr_exr_saved_path),
                        str(hdr_jxr_saved_path),
                    ):
                        hdr_doc.record_export_variant(v_rec)
            failed_part = hdr_label if sdr_saved_path is not None else "SDR PNG (.png)"
            return DualExportResult(
                ok=False,
                export_format=norm_fmt,
                capture_id=cap_id,
                shared_basename=stem,
                sdr_png_path=sdr_saved_path,
                hdr_exr_path=hdr_exr_saved_path,
                hdr_jxr_path=hdr_jxr_saved_path,
                decoded_exr=decoded_exr,
                decoded_jxr=decoded_jxr,
                variants=[
                    v
                    for v in variants
                    if v.file_path
                    in (str(sdr_saved_path), str(hdr_exr_saved_path), str(hdr_jxr_saved_path))
                ],
                partial_failure=True,
                failed_stage=failed_part,
                error_message=(
                    f"Partial dual-export failure: {failed_part} failed to save ({type(exc).__name__}: {exc})."
                ),
            )
        if is_dual_fmt and (sdr_was_preexisting or use_staged_commit) and len(variants) == 1:
            return DualExportResult(
                ok=False,
                export_format=norm_fmt,
                capture_id=cap_id,
                shared_basename=stem,
                sdr_png_path=None,
                hdr_exr_path=None,
                hdr_jxr_path=None,
                decoded_exr=None,
                decoded_jxr=None,
                variants=[],
                partial_failure=True,
                failed_stage=hdr_label,
                error_message=(
                    f"Dual-export aborted when {hdr_label} failed ({type(exc).__name__}: {exc}); "
                    "existing files were preserved unmodified."
                ),
            )
        raise
    finally:
        _unregister_active_export_transaction(eff_tx_id)
        if release_document_after_export and hdr_doc is not None:
            hdr_doc.release()


# =============================================================================
# Single-Capture HDR & WCG Radiometric Diagnostics (Prompt 02 — P0-A & P0-B)
# =============================================================================

def compute_stage_radiometric_summary(
    pixels: Optional[np.ndarray],
    *,
    stage_name: str,
    is_hdr_float: bool = True,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
) -> Dict[str, Any]:
    """
    Computes privacy-safe radiometric statistics for a single pipeline stage (`float16`/`float32`
    linear scRGB or `uint8` sRGB) without retaining pixel buffers.
    """
    if pixels is None or not isinstance(pixels, np.ndarray) or pixels.size == 0:
        return {
            "stage_name": str(stage_name),
            "available": False,
        }

    arr = np.asarray(pixels)
    h = int(arr.shape[0]) if arr.ndim >= 2 else 1
    w = int(arr.shape[1]) if arr.ndim >= 2 else int(arr.size)
    ch = int(arr.shape[2]) if arr.ndim >= 3 else 1
    contig = np.ascontiguousarray(arr[..., :3] if (arr.ndim == 3 and arr.shape[2] >= 3) else arr)
    sha256_hex = hashlib.sha256(contig.tobytes()).hexdigest()

    if not is_hdr_float or arr.dtype == np.uint8:
        u8 = contig.astype(np.float32)
        total_px = max(1, h * w)
        peak_ch = np.max(u8, axis=-1) if u8.ndim == 3 else u8
        clipped_255 = int(np.count_nonzero(peak_ch >= 254.5))
        return {
            "stage_name": str(stage_name),
            "available": True,
            "is_hdr_float": False,
            "width": w,
            "height": h,
            "channels": int(contig.shape[2]) if contig.ndim == 3 else ch,
            "dtype": str(arr.dtype),
            "sha256_hex": sha256_hex,
            "min_u8": round(float(np.min(u8)), 2),
            "median_p50_u8": round(float(np.percentile(peak_ch, 50.0)), 2),
            "p90_u8": round(float(np.percentile(peak_ch, 90.0)), 2),
            "p99_u8": round(float(np.percentile(peak_ch, 99.0)), 2),
            "max_u8": round(float(np.max(u8)), 2),
            "clipped_255_pixels": clipped_255,
            "fraction_clipped_255": round(float(clipped_255) / float(total_px), 6),
        }

    eff_ws = max(0.1, float(white_scale if math.isfinite(white_scale) else DEFAULT_SDR_WHITE_SCALE))
    sdr_white_nits = eff_ws * SCRGB_NOMINAL_UNIT_NITS

    f32 = contig.astype(np.float32)
    nan_count = int(np.count_nonzero(np.isnan(f32)))
    posinf_count = int(np.count_nonzero(np.isposinf(f32)))
    neginf_count = int(np.count_nonzero(np.isneginf(f32)))
    clean = np.nan_to_num(f32, copy=True, nan=0.0, posinf=65504.0, neginf=-64.0)

    total_px = max(1, h * w)
    if clean.ndim == 3 and clean.shape[2] >= 3:
        r = clean[..., 0]
        g = clean[..., 1]
        b = clean[..., 2]
        luma_scrgb = (
            0.2126 * r
            + 0.7152 * g
            + 0.0722 * b
        )
        max_ch = np.maximum(r, np.maximum(g, b))
        min_ch = np.minimum(r, np.minimum(g, b))
    else:
        luma_scrgb = clean.reshape((h, w))
        max_ch = luma_scrgb
        min_ch = luma_scrgb

    luma_nits = np.maximum(luma_scrgb, 0.0) * SCRGB_NOMINAL_UNIT_NITS
    min_ch_val = float(np.min(min_ch))
    max_ch_val = float(np.max(max_ch))
    above_80 = int(np.count_nonzero(max_ch > 1.0005))
    above_sdr_white = int(np.count_nonzero(max_ch > eff_ws * 1.001))
    wcg_neg_px = int(np.count_nonzero(min_ch < -1e-4))
    headroom_vs_sdr = max_ch_val / eff_ws if eff_ws > 1e-6 else 0.0
    headroom_stops = math.log2(max(headroom_vs_sdr, 1e-6)) if headroom_vs_sdr > 0 else 0.0

    return {
        "stage_name": str(stage_name),
        "available": True,
        "is_hdr_float": True,
        "width": w,
        "height": h,
        "channels": int(contig.shape[2]) if contig.ndim == 3 else ch,
        "dtype": str(arr.dtype),
        "sha256_hex": sha256_hex,
        "nan_count": nan_count,
        "posinf_count": posinf_count,
        "neginf_count": neginf_count,
        "sdr_white_scale": round(eff_ws, 4),
        "sdr_white_nits": round(sdr_white_nits, 2),
        "min_channel_scrgb": round(min_ch_val, 6),
        "max_channel_scrgb": round(max_ch_val, 6),
        "channel_max_nits": round(max_ch_val * SCRGB_NOMINAL_UNIT_NITS, 2),
        "luma_min_nits": round(float(np.min(luma_nits)), 2),
        "luma_median_p50_nits": round(float(np.percentile(luma_nits, 50.0)), 2),
        "luma_p90_nits": round(float(np.percentile(luma_nits, 90.0)), 2),
        "luma_p99_nits": round(float(np.percentile(luma_nits, 99.0)), 2),
        "luma_max_nits": round(float(np.max(luma_nits)), 2),
        "pixels_above_nominal_80_nits": above_80,
        "fraction_above_nominal_80_nits": round(float(above_80) / float(total_px), 6),
        "pixels_above_sdr_white": above_sdr_white,
        "fraction_above_sdr_white": round(float(above_sdr_white) / float(total_px), 6),
        "wide_gamut_negative_pixels": wcg_neg_px,
        "fraction_wide_gamut_negative": round(float(wcg_neg_px) / float(total_px), 6),
        "headroom_ratio_vs_sdr_white": round(headroom_vs_sdr, 4),
        "headroom_stops_vs_sdr_white": round(headroom_stops, 4),
        "has_genuine_hdr_headroom_above_sdr_white": bool(above_sdr_white > 0),
        "has_wide_gamut_negatives": bool(wcg_neg_px > 0),
    }


def _slice_roi_box(arr: np.ndarray, box: Sequence[int]) -> np.ndarray:
    h, w = int(arr.shape[0]), int(arr.shape[1])
    x, y, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    x0 = max(0, min(w - 1, x))
    y0 = max(0, min(h - 1, y))
    x1 = max(x0 + 1, min(w, x0 + max(1, bw)))
    y1 = max(y0 + 1, min(h, y0 + max(1, bh)))
    return arr[y0:y1, x0:x1]


def analyze_wcg_hdr_roi_pair(
    buffer_rgb: np.ndarray,
    *,
    roi_box: Tuple[int, int, int, int],
    inner_letter_box: Optional[Tuple[int, int, int, int]] = None,
    outer_bg_box: Optional[Tuple[int, int, int, int]] = None,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    label: str = "roi",
) -> Dict[str, Any]:
    """
    Analyzes an opt-in ROI (such as the Blur Busters / TestUFO left `WCG` square or right `HDR`
    square) and quantifies contrast between `inner_letter_box` (the `WCG` / `HDR` letters) and
    `outer_bg_box` (the surrounding square background).
    """
    is_hdr_float = buffer_rgb.dtype != np.uint8
    roi_patch = _slice_roi_box(buffer_rgb, roi_box)
    summary = compute_stage_radiometric_summary(
        roi_patch,
        stage_name=f"roi_{label}",
        is_hdr_float=is_hdr_float,
        white_scale=white_scale,
    )
    summary["roi_box"] = [int(v) for v in roi_box]

    if inner_letter_box is not None and outer_bg_box is not None:
        letter_patch = _slice_roi_box(buffer_rgb, inner_letter_box).astype(np.float32)
        bg_patch = _slice_roi_box(buffer_rgb, outer_bg_box).astype(np.float32)
        letter_mean = np.mean(letter_patch[..., :3], axis=(0, 1))
        bg_mean = np.mean(bg_patch[..., :3], axis=(0, 1))
        ch_diff = np.abs(letter_mean - bg_mean)
        l1_diff = float(np.sum(ch_diff))
        max_ch_diff = float(np.max(ch_diff))

        if is_hdr_float:
            l_luma = float(
                0.2126 * letter_mean[0]
                + 0.7152 * letter_mean[1]
                + 0.0722 * letter_mean[2]
            ) * SCRGB_NOMINAL_UNIT_NITS
            b_luma = float(
                0.2126 * bg_mean[0]
                + 0.7152 * bg_mean[1]
                + 0.0722 * bg_mean[2]
            ) * SCRGB_NOMINAL_UNIT_NITS
            hi_l = max(l_luma, b_luma, 0.0)
            lo_l = max(min(l_luma, b_luma), 0.0)
            contrast_ratio = (hi_l + 0.05) / (lo_l + 0.05)
            summary["letter_vs_background"] = {
                "letter_mean_scrgb": [round(float(v), 4) for v in letter_mean],
                "background_mean_scrgb": [round(float(v), 4) for v in bg_mean],
                "channel_abs_diff_scrgb": [round(float(v), 4) for v in ch_diff],
                "l1_channel_diff_scrgb": round(l1_diff, 4),
                "letter_luma_nits": round(l_luma, 2),
                "background_luma_nits": round(b_luma, 2),
                "delta_luma_nits": round(abs(l_luma - b_luma), 2),
                "contrast_ratio": round(contrast_ratio, 4),
                "letter_visibly_distinguishable": bool(max_ch_diff > 0.05 or abs(l_luma - b_luma) > 4.0),
            }
        else:
            summary["letter_vs_background"] = {
                "letter_mean_rgb_u8": [round(float(v), 2) for v in letter_mean],
                "background_mean_rgb_u8": [round(float(v), 2) for v in bg_mean],
                "channel_abs_diff_u8": [round(float(v), 2) for v in ch_diff],
                "l1_channel_diff_u8": round(l1_diff, 2),
                "max_channel_diff_u8": round(max_ch_diff, 2),
                "letter_visibly_distinguishable": bool(max_ch_diff >= 6.0 or l1_diff >= 10.0),
            }

    return summary


def compute_djv_viewing_guidance(
    max_channel_scrgb: float,
    *,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
) -> Dict[str, Any]:
    """
    Computes exact viewer exposure guidance for inspecting a Windows linear-scRGB OpenEXR file
    (`1.0 == 80 nits`) in DJV or another linear EXR viewer whose default `Exposure = 0.0 EV`
    viewport clips values `> 1.0`.
    """
    eff_ws = max(0.1, float(white_scale if math.isfinite(white_scale) else DEFAULT_SDR_WHITE_SCALE))
    sdr_white_nits = eff_ws * SCRGB_NOMINAL_UNIT_NITS
    peak_scrgb = max(0.0, float(max_channel_scrgb))
    peak_nits = peak_scrgb * SCRGB_NOMINAL_UNIT_NITS

    ev_to_normalize_sdr_white = -math.log2(eff_ws) if eff_ws > 1e-6 else 0.0
    ev_to_fit_peak_under_one = -math.log2(peak_scrgb) if peak_scrgb > 1.0 else 0.0

    return {
        "exr_color_space": SCRGB_COLOR_SPACE_ID,
        "nominal_1_0_nits": SCRGB_NOMINAL_UNIT_NITS,
        "sdr_reference_white_scrgb": round(eff_ws, 4),
        "sdr_reference_white_nits": round(sdr_white_nits, 2),
        "measured_peak_channel_scrgb": round(peak_scrgb, 4),
        "measured_peak_channel_nits": round(peak_nits, 2),
        "clips_at_djv_default_0ev": bool(peak_scrgb > 1.0005),
        "sdr_white_also_exceeds_1_0_in_raw_scrgb": bool(eff_ws > 1.0005),
        "recommended_djv_exposure_ev_for_sdr_white": round(ev_to_normalize_sdr_white, 2),
        "recommended_djv_exposure_ev_for_hdr_highlights": round(ev_to_fit_peak_under_one - 0.25, 2),
        "explanation": (
            f"Windows linear scRGB stores 80 nits at 1.0 and your SDR reference white ({sdr_white_nits:.0f} nits) "
            f"at {eff_ws:.2f}. Because DJV\x27s default un-tone-mapped viewport clips all values >= 1.0 to 255, "
            f"both the {eff_ws:.2f} SDR square and {peak_scrgb:.2f} ({peak_nits:.0f} nits) HDR highlights clip "
            f"to flat magenta at 0.0 EV. Lower DJV Exposure to {ev_to_fit_peak_under_one - 0.25:.2f} EV "
            "(or open the .exr in Prismwake HDR Studio) to bring the HDR lettering below 1.0 and reveal full contrast."
        ),
    }




def _validate_single_box(
    box: Any,
    *,
    field_name: str,
    roi_name: str,
    image_width: int,
    image_height: int,
) -> Tuple[int, int, int, int]:
    if not isinstance(box, (tuple, list)) or len(box) != 4:
        raise ValueError(
            f"ROI {roi_name!r} {field_name} must be a 4-element (x, y, w, h) sequence; got {box!r}."
        )
    try:
        x, y, w, h = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ROI {roi_name!r} {field_name} contains non-integer coordinates: {box!r}") from exc
    if w < 2 or h < 2:
        raise ValueError(
            f"ROI {roi_name!r} {field_name} width and height must be >= 2 pixels; got {box!r}."
        )
    if x < 0 or y < 0 or (x + w) > image_width or (y + h) > image_height:
        raise ValueError(
            f"ROI {roi_name!r} {field_name} {box!r} is out of bounds for image dimensions {image_width}x{image_height}."
        )
    return (x, y, w, h)


def validate_diagnostic_roi_spec(
    roi_name: str,
    roi_spec: Mapping[str, Any],
    image_width: int,
    image_height: int,
) -> Tuple[Tuple[int, int, int, int], Optional[Tuple[int, int, int, int]], Optional[Tuple[int, int, int, int]]]:
    """
    Strictly validates an opt-in ROI specification (`roi_box`, optional `inner_letter_box`
    and `outer_bg_box`) against `(image_width, image_height)`. Raises `ValueError` on
    negative, zero-sized, or out-of-bounds coordinates.
    """
    if not isinstance(roi_spec, Mapping) or "roi_box" not in roi_spec:
        raise ValueError(f"ROI {roi_name!r} must be a mapping containing 'roi_box'; got {roi_spec!r}.")
    r_box = _validate_single_box(
        roi_spec["roi_box"],
        field_name="roi_box",
        roi_name=roi_name,
        image_width=image_width,
        image_height=image_height,
    )
    in_box: Optional[Tuple[int, int, int, int]] = None
    out_box: Optional[Tuple[int, int, int, int]] = None
    if roi_spec.get("inner_letter_box") is not None:
        in_box = _validate_single_box(
            roi_spec["inner_letter_box"],
            field_name="inner_letter_box",
            roi_name=roi_name,
            image_width=image_width,
            image_height=image_height,
        )
    if roi_spec.get("outer_bg_box") is not None:
        out_box = _validate_single_box(
            roi_spec["outer_bg_box"],
            field_name="outer_bg_box",
            roi_name=roi_name,
            image_width=image_width,
            image_height=image_height,
        )
    return (r_box, in_box, out_box)


def evaluate_hdr_capture_verification_states(
    *,
    is_hdr_surface: bool,
    dxgi_format_code: int,
    stage1_raw: Mapping[str, Any],
    stage2_source: Optional[Mapping[str, Any]] = None,
    roi_reports: Optional[Mapping[str, Any]] = None,
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    headroom_threshold_ratio: float = 1.05,
) -> Dict[str, Any]:
    """
    Computes distinct, machine-readable verification states for a capture without conflating
    an FP16 container with measured HDR content or TestUFO ROI letter contrast:
      1. `fp16_surface_status`: `"FP16_SURFACE_CONFIRMED"` vs `"SDR_8BIT_SURFACE"`.
      2. `above_sdr_pixels_status`: `"ABOVE_SDR_PIXELS_CONFIRMED"` vs `"NO_PIXELS_ABOVE_SDR_WHITE"`.
      3. `hdr_letter_contrast_status`: `"HDR_LETTER_CONTRAST_CONFIRMED"`, `"HDR_LETTER_CONTRAST_NOT_DETECTED"`, or `"UNVERIFIED"`.
      4. `wcg_gamut_status`: distinguishes raw negative scRGB preservation from visible SDR tone-map contrast.
      5. `overall_verdict`: `"HDR_CONTENT_AND_LETTER_CONTRAST_CONFIRMED"`, `"HDR_CONTENT_MEASURED_LETTER_CONTRAST_UNVERIFIED"`,
         `"SDR_ONLY_CONTENT"`, `"INCONCLUSIVE"`, or `"SDR_SURFACE_FALLBACK"`.
    """
    eff_ws = max(0.1, float(white_scale if math.isfinite(white_scale) else DEFAULT_SDR_WHITE_SCALE))
    sdr_white_nits = eff_ws * SCRGB_NOMINAL_UNIT_NITS
    active_stage = (
        stage2_source
        if (stage2_source is not None and stage2_source.get("available"))
        else stage1_raw
    )
    dtype_str = str(active_stage.get("dtype", ""))
    fp16_ok = bool(
        is_hdr_surface
        and active_stage.get("is_hdr_float", False)
        and dtype_str in ("float16", "float32")
        and int(dxgi_format_code) == 10
    )
    fp16_status = "FP16_SURFACE_CONFIRMED" if fp16_ok else "SDR_8BIT_SURFACE"

    max_scrgb = float(active_stage.get("max_channel_scrgb", 0.0) or 0.0)
    max_nits = float(active_stage.get("channel_max_nits", 0.0) or 0.0)
    hr_ratio = float(active_stage.get("headroom_ratio_vs_sdr_white", 0.0) or 0.0)
    px_above_sdr = int(active_stage.get("pixels_above_sdr_white", 0) or 0)
    frac_above_sdr = float(active_stage.get("fraction_above_sdr_white", 0.0) or 0.0)
    pct_above_sdr = round(frac_above_sdr * 100.0, 4)

    thresh_ratio = max(1.01, float(headroom_threshold_ratio))
    above_sdr_ok = bool(fp16_ok and px_above_sdr > 0 and hr_ratio >= thresh_ratio)
    above_sdr_status = (
        "ABOVE_SDR_PIXELS_CONFIRMED" if above_sdr_ok else "NO_PIXELS_ABOVE_SDR_WHITE"
    )

    rois = dict(roi_reports or {})
    hdr_roi = rois.get("hdr")
    if hdr_roi is None:
        hdr_contrast_status = "UNVERIFIED"
        hdr_contrast_reason = (
            "No --roi-hdr foreground/background ROI was provided; cannot verify TestUFO HDR lettering contrast from full-frame statistics alone."
        )
    else:
        scrgb_roi = hdr_roi.get("linear_scrgb_source", {})
        exr_roi = hdr_roi.get("openexr_readback", scrgb_roi)
        lvb_scrgb = scrgb_roi.get("letter_vs_background", {})
        lvb_exr = exr_roi.get("letter_vs_background", lvb_scrgb)
        roi_has_hdr = bool(scrgb_roi.get("has_genuine_hdr_headroom_above_sdr_white", False))
        roi_distinguishable = bool(
            lvb_scrgb.get("letter_visibly_distinguishable", False)
            and lvb_exr.get("letter_visibly_distinguishable", False)
        )
        if fp16_ok and roi_has_hdr and roi_distinguishable:
            hdr_contrast_status = "HDR_LETTER_CONTRAST_CONFIRMED"
            hdr_contrast_reason = (
                f"Measured HDR ROI letter-vs-background contrast ratio={lvb_scrgb.get('contrast_ratio', 1.0):.2f}x "
                f"(delta={lvb_scrgb.get('delta_luma_nits', 0.0):.1f} nits) above SDR white."
            )
        else:
            hdr_contrast_status = "HDR_LETTER_CONTRAST_NOT_DETECTED"
            hdr_contrast_reason = (
                "Provided --roi-hdr did not exhibit measured above-SDR-white foreground/background separation."
            )

    wcg_roi = rois.get("wcg")
    if wcg_roi is None:
        wcg_status_dict: Dict[str, Any] = {
            "status": "UNVERIFIED",
            "raw_negative_scrgb_status": "UNVERIFIED",
            "sdr_tonemap_wcg_contrast_status": "UNVERIFIED",
        }
    else:
        wcg_scrgb = wcg_roi.get("linear_scrgb_source", {})
        wcg_sdr = wcg_roi.get("tone_mapped_sdr_png", {})
        neg_px = int(wcg_scrgb.get("wide_gamut_negative_pixels", 0) or 0)
        raw_neg_status = (
            "RAW_NEGATIVE_SCRGB_PRESERVED" if neg_px > 0 else "NO_NEGATIVE_SCRGB_MEASURED"
        )
        sdr_wcg_dist = bool(
            wcg_sdr.get("letter_vs_background", {}).get("letter_visibly_distinguishable", False)
        )
        sdr_wcg_status = (
            "SDR_WCG_CONTRAST_CONFIRMED" if sdr_wcg_dist else "SDR_WCG_CONTRAST_NOT_DETECTED"
        )
        wcg_status_dict = {
            "status": "WCG_CONTRAST_CONFIRMED" if sdr_wcg_dist else "WCG_CONTRAST_NOT_DETECTED",
            "raw_negative_scrgb_status": raw_neg_status,
            "wide_gamut_negative_pixels": neg_px,
            "min_channel_scrgb": wcg_scrgb.get("min_channel_scrgb", 0.0),
            "sdr_tonemap_wcg_contrast_status": sdr_wcg_status,
        }

    if fp16_status != "FP16_SURFACE_CONFIRMED":
        overall_verdict = "SDR_SURFACE_FALLBACK"
    elif above_sdr_status != "ABOVE_SDR_PIXELS_CONFIRMED":
        overall_verdict = "SDR_ONLY_CONTENT"
    elif hdr_contrast_status == "UNVERIFIED":
        overall_verdict = "HDR_CONTENT_MEASURED_LETTER_CONTRAST_UNVERIFIED"
    elif hdr_contrast_status == "HDR_LETTER_CONTRAST_CONFIRMED":
        overall_verdict = "HDR_CONTENT_AND_LETTER_CONTRAST_CONFIRMED"
    else:
        overall_verdict = "INCONCLUSIVE"

    return {
        "fp16_surface_status": fp16_status,
        "above_sdr_pixels_status": above_sdr_status,
        "above_sdr_pixels_details": {
            "threshold_ratio_vs_sdr_white": round(thresh_ratio, 4),
            "threshold_scrgb": round(eff_ws * thresh_ratio, 4),
            "threshold_nits": round(sdr_white_nits * thresh_ratio, 2),
            "measured_max_scrgb": round(max_scrgb, 4),
            "measured_max_nits": round(max_nits, 2),
            "measured_headroom_ratio_vs_sdr_white": round(hr_ratio, 4),
            "pixels_above_sdr_white": px_above_sdr,
            "percentage_above_sdr_white": pct_above_sdr,
        },
        "hdr_letter_contrast_status": hdr_contrast_status,
        "hdr_letter_contrast_reason": hdr_contrast_reason,
        "wcg_gamut_status": wcg_status_dict,
        "overall_verdict": overall_verdict,
    }


def build_hdr_capture_diagnostic_report(
    frame: Any,
    *,
    hdr_doc: Optional[HdrCaptureDocument] = None,
    export_result: Optional[Any] = None,
    opt_in_rois: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Generates an opt-in, privacy-conscious diagnostic report for a single capture across all
    conversion stages without storing screenshots, OCR text, or raw pixel arrays.
    """
    from .color_science import tone_map_scrgb_to_srgb
    from .document import ToneMapParameters
    from .exr_io import decode_openexr_via_external_codec

    raw_hdr = getattr(frame, "raw_scrgb_float", None)
    is_hdr = bool(getattr(frame, "is_hdr_surface", False) and isinstance(raw_hdr, np.ndarray))
    ws = float(getattr(frame, "detected_white_scale", DEFAULT_SDR_WHITE_SCALE) or DEFAULT_SDR_WHITE_SCALE)
    sdr_white_nits = ws * SCRGB_NOMINAL_UNIT_NITS

    mon_dev = str(getattr(frame, "win32_device_name", "") or getattr(frame, "display_device", "") or "\\\\.\\DISPLAY1")
    cap_api = str(
        getattr(frame, "capture_api", "")
        or ("dxgi_duplication_fp16" if is_hdr else "sdr_capture")
    )
    dxgi_fmt_name = str(
        getattr(frame, "dxgi_format_name", "")
        or ("DXGI_FORMAT_R16G16B16A16_FLOAT" if is_hdr else "DXGI_FORMAT_B8G8R8A8_UNORM")
    )
    dxgi_fmt_code = int(getattr(frame, "dxgi_format_code", 10 if is_hdr else 87))
    adv_color_info = dict(getattr(frame, "os_advanced_color_info", {}) or {})

    stage1_raw = compute_stage_radiometric_summary(
        raw_hdr if is_hdr else getattr(frame, "srgb_image", None),
        stage_name="stage_1_raw_capture",
        is_hdr_float=is_hdr,
        white_scale=ws,
    )

    stage2_source: Dict[str, Any] = {"stage_name": "stage_2_cropped_hdr_source", "available": False}
    stage3_studio: Dict[str, Any] = {"stage_name": "stage_3_studio_document", "available": False}
    if hdr_doc is not None:
        if hdr_doc.can_export_genuine_hdr and hdr_doc.hdr_source is not None:
            src_px = hdr_doc.hdr_source.pixels_readonly
            stage2_source = compute_stage_radiometric_summary(
                src_px,
                stage_name="stage_2_cropped_hdr_source",
                is_hdr_float=True,
                white_scale=hdr_doc.tone_map_params.white_scale,
            )
            stage2_source["sanitization_report"] = hdr_doc.hdr_source.sanitization_report.to_dict()
            stage2_source["integrity_verified"] = bool(hdr_doc.hdr_source.verify_integrity())
            stage2_source["crop_metadata"] = hdr_doc.crop_metadata.to_dict()

        stage3_studio = {
            "stage_name": "stage_3_studio_document",
            "available": True,
            "capture_id": hdr_doc.capture_id,
            "is_genuine_hdr": hdr_doc.is_genuine_hdr,
            "has_measured_hdr_headroom_above_sdr_white": hdr_doc.has_measured_hdr_headroom,
            "hdr_headroom_warning": hdr_doc.hdr_headroom_warning,
            "tone_map_params": hdr_doc.tone_map_params.to_dict(),
            "annotation_count": len(hdr_doc.annotations_snapshot),
            "annotation_reference_white_nits": round(float(hdr_doc.annotation_reference_white_nits), 2),
            "hdr_source_unmodified_by_preview": (
                bool(hdr_doc.hdr_source.verify_integrity()) if hdr_doc.hdr_source is not None else True
            ),
        }

    stage4_exr: Dict[str, Any] = {"stage_name": "stage_4_exr_readback", "available": False}
    stage5_png: Dict[str, Any] = {"stage_name": "stage_5_sdr_png_output", "available": False}

    exr_pixels_for_roi: Optional[np.ndarray] = None
    png_pixels_for_roi: Optional[np.ndarray] = None

    if export_result is not None:
        exr_path = getattr(export_result, "hdr_exr_path", None)
        if exr_path is not None and Path(exr_path).is_file():
            dec_exr = read_openexr_file(exr_path)
            exr_pixels_for_roi = dec_exr.rgb_pixels
            stage4_exr = compute_stage_radiometric_summary(
                dec_exr.rgb_pixels,
                stage_name="stage_4_exr_readback",
                is_hdr_float=True,
                white_scale=ws,
            )
            stage4_exr["file_path_name"] = Path(exr_path).name
            stage4_exr["file_size_bytes"] = dec_exr.file_size_bytes
            stage4_exr["file_sha256_hex"] = dec_exr.sha256_hex
            stage4_exr["pixel_type"] = dec_exr.pixel_type
            stage4_exr["compression"] = dec_exr.compression
            stage4_exr["white_luminance"] = dec_exr.white_luminance
            stage4_exr["djv_viewing_guidance"] = compute_djv_viewing_guidance(
                stage4_exr.get("max_channel_scrgb", 0.0),
                white_scale=ws,
            )
            if hdr_doc is not None and hdr_doc.hdr_source is not None and not hdr_doc.annotations_snapshot:
                src_f32 = hdr_doc.hdr_source.pixels_readonly.astype(np.float32)
                exr_f32 = dec_exr.rgb_pixels.astype(np.float32)
                if src_f32.shape == exr_f32.shape:
                    stage4_exr["max_abs_diff_vs_stage2_scrgb"] = round(
                        float(np.max(np.abs(src_f32 - exr_f32))), 6
                    )
            ext_arr = decode_openexr_via_external_codec(Path(exr_path))
            stage4_exr["independent_external_codec_verified"] = ext_arr is not None
            if ext_arr is not None:
                stage4_exr["independent_external_max_abs_diff"] = round(
                    float(np.max(np.abs(ext_arr.astype(np.float32) - dec_exr.rgb_pixels.astype(np.float32)))),
                    6,
                )

        png_path = getattr(export_result, "sdr_png_path", None)
        if png_path is not None and Path(png_path).is_file():
            from PIL import Image
            png_arr = np.asarray(Image.open(png_path).convert("RGB"), dtype=np.uint8)
            png_pixels_for_roi = png_arr
            stage5_png = compute_stage_radiometric_summary(
                png_arr,
                stage_name="stage_5_sdr_png_output",
                is_hdr_float=False,
                white_scale=ws,
            )
            stage5_png["file_path_name"] = Path(png_path).name
            stage5_png["file_size_bytes"] = int(Path(png_path).stat().st_size)
            stage5_png["file_sha256_hex"] = hashlib.sha256(Path(png_path).read_bytes()).hexdigest()

    roi_reports: Dict[str, Any] = {}
    if opt_in_rois:
        src_buf = (
            hdr_doc.hdr_source.pixels_readonly
            if (hdr_doc is not None and hdr_doc.can_export_genuine_hdr and hdr_doc.hdr_source is not None)
            else (raw_hdr if is_hdr else None)
        )
        sdr_buf = png_pixels_for_roi
        if sdr_buf is None and src_buf is not None:
            sdr_buf = tone_map_scrgb_to_srgb(
                src_buf,
                params=hdr_doc.tone_map_params if hdr_doc is not None else ToneMapParameters(white_scale=ws),
            )
        ref_buf_for_bounds = src_buf if src_buf is not None else (sdr_buf if sdr_buf is not None else getattr(frame, "srgb_image", None))
        bound_h = int(ref_buf_for_bounds.shape[0]) if isinstance(ref_buf_for_bounds, np.ndarray) and ref_buf_for_bounds.ndim >= 2 else int(getattr(frame, "full_height", 1080))
        bound_w = int(ref_buf_for_bounds.shape[1]) if isinstance(ref_buf_for_bounds, np.ndarray) and ref_buf_for_bounds.ndim >= 2 else int(getattr(frame, "full_width", 1920))

        for roi_name, roi_spec in opt_in_rois.items():
            r_box, in_box, out_box = validate_diagnostic_roi_spec(
                str(roi_name), roi_spec, bound_w, bound_h
            )
            entry_rep: Dict[str, Any] = {}
            if src_buf is not None:
                entry_rep["linear_scrgb_source"] = analyze_wcg_hdr_roi_pair(
                    src_buf,
                    roi_box=r_box,
                    inner_letter_box=in_box,
                    outer_bg_box=out_box,
                    white_scale=ws,
                    label=f"{roi_name}_scrgb",
                )
            if exr_pixels_for_roi is not None:
                entry_rep["openexr_readback"] = analyze_wcg_hdr_roi_pair(
                    exr_pixels_for_roi,
                    roi_box=r_box,
                    inner_letter_box=in_box,
                    outer_bg_box=out_box,
                    white_scale=ws,
                    label=f"{roi_name}_exr",
                )
            if sdr_buf is not None:
                entry_rep["tone_mapped_sdr_png"] = analyze_wcg_hdr_roi_pair(
                    sdr_buf,
                    roi_box=r_box,
                    inner_letter_box=in_box,
                    outer_bg_box=out_box,
                    white_scale=ws,
                    label=f"{roi_name}_sdr_png",
                )
            roi_reports[str(roi_name)] = entry_rep

    verification_states = evaluate_hdr_capture_verification_states(
        is_hdr_surface=is_hdr,
        dxgi_format_code=dxgi_fmt_code,
        stage1_raw=stage1_raw,
        stage2_source=stage2_source,
        roi_reports=roi_reports,
        white_scale=ws,
    )

    # Resolve actual display peak luminance provenance from document snapshot or frame OS metadata
    mon_snap = getattr(hdr_doc, "monitor_profile_snapshot", None) if hdr_doc is not None else None
    if isinstance(mon_snap, Mapping) and mon_snap.get("effective_peak_nits") is not None:
        disp_peak_nits = round(float(mon_snap["effective_peak_nits"]), 2)
        disp_peak_src = str(mon_snap.get("peak_luminance_source") or "estimated")
        disp_peak_lbl = str(
            mon_snap.get("peak_luminance_badge")
            or f"{disp_peak_nits:.0f} nits ({'Manual Override' if disp_peak_src == 'manual_override' else ('Windows Reported' if disp_peak_src == 'windows_reported' else 'Estimated')})"
        )
        disp_ff_nits = mon_snap.get("windows_reported_max_full_frame_nits")
    else:
        from .monitor_profiles import (
            DEFAULT_ESTIMATED_HDR_PEAK_NITS,
            DEFAULT_ESTIMATED_SDR_PEAK_NITS,
            validate_windows_reported_full_frame_nits,
            validate_windows_reported_peak_nits,
        )
        raw_frame_peak = getattr(frame, "windows_reported_peak_nits", None)
        if raw_frame_peak is None and isinstance(adv_color_info, Mapping):
            raw_frame_peak = adv_color_info.get(
                "windows_reported_peak_nits", adv_color_info.get("dxgi_max_luminance_nits")
            )
        valid_peak = validate_windows_reported_peak_nits(raw_frame_peak, hdr_enabled=is_hdr)
        raw_frame_ff = getattr(frame, "windows_reported_max_full_frame_nits", None)
        if raw_frame_ff is None and isinstance(adv_color_info, Mapping):
            raw_frame_ff = adv_color_info.get(
                "windows_reported_max_full_frame_nits", adv_color_info.get("dxgi_max_full_frame_luminance_nits")
            )
        disp_ff_nits = validate_windows_reported_full_frame_nits(raw_frame_ff, hdr_enabled=is_hdr)
        if valid_peak is not None:
            disp_peak_nits = round(float(valid_peak), 2)
            disp_peak_src = "windows_reported"
            disp_peak_lbl = f"{disp_peak_nits:.0f} nits (Windows Reported)"
        else:
            disp_peak_nits = float(DEFAULT_ESTIMATED_HDR_PEAK_NITS if is_hdr else DEFAULT_ESTIMATED_SDR_PEAK_NITS)
            disp_peak_src = "estimated"
            disp_peak_lbl = f"{disp_peak_nits:.0f} nits (Estimated)"

    return {
        "schema_version": 1,
        "verification_states": verification_states,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "privacy_notice": (
            "Opt-in diagnostic report: contains radiometric statistics and hashes only; "
            "no screenshots, full pixel dumps, or OCR text are included."
        ),
        "platform": os.sys.platform,
        "capture_provenance": {
            "monitor_device_name": mon_dev,
            "monitor_hmonitor": int(getattr(frame, "hmonitor", 0) or 0),
            "adapter_description": str(getattr(frame, "adapter_description", "") or ""),
            "capture_api": cap_api,
            "dxgi_format_code": dxgi_fmt_code,
            "dxgi_format_name": dxgi_fmt_name,
            "is_hdr_surface": is_hdr,
            "os_advanced_color_info": adv_color_info,
            "windows_sdr_white_scale": round(ws, 4),
            "windows_sdr_white_nits": round(sdr_white_nits, 2),
            "display_peak_luminance_nits": disp_peak_nits,
            "display_peak_luminance_provenance": disp_peak_src,
            "display_peak_luminance_label": disp_peak_lbl,
            "windows_reported_max_full_frame_nits": (
                round(float(disp_ff_nits), 2) if disp_ff_nits is not None else None
            ),
        },
        "stages": {
            "stage_1_raw_capture": stage1_raw,
            "stage_2_cropped_hdr_source": stage2_source,
            "stage_3_studio_document": stage3_studio,
            "stage_4_exr_readback": stage4_exr,
            "stage_5_sdr_png_output": stage5_png,
        },
        "opt_in_rois": roi_reports,
    }


def export_hdr_capture_diagnostic_json(
    report: Mapping[str, Any],
    output_path: Path | str,
) -> Path:
    """Atomically writes a diagnostic report JSON dictionary to `output_path`."""
    dest = Path(output_path).expanduser()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.tmp"
    serialized = json.dumps(dict(report), indent=2)
    tmp.write_text(serialized, encoding="utf-8")
    os.replace(str(tmp), str(dest))
    return dest
