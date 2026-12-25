"""
Prismwake v0.3.0 — Persistent Searchable Linked HDR/SDR Screenshot History (`history`)
======================================================================================
Local-first SQLite + FTS5 screenshot history storage, non-destructive HDR Studio project
persistence, cancellable batch re-export, and Frutiger Aqua gallery UI:
  - Separates metadata database (`history.db`), managed SDR previews (`images/`),
    bounded thumbnail cache (`thumbnails/`), retained HDR float sources (`hdr_sources/`),
    and non-destructive JSON project manifests (`projects/`).
  - Automatic pre-migration `.bak` backup when upgrading from v0.2.0 (`schema_version < 3`)
    to v0.3.0 (`HISTORY_SCHEMA_VERSION = 3`).
  - One logical `HistoryEntry` per capture linking all exported variants (`SDR PNG`, `EXR`,
    `JXR`, `Dual PNG+EXR`, `Dual PNG+JXR`, and batch/Studio re-exports) without duplicate cards.
  - Supports reopening retained HDR captures directly in `HdrStudioWindow`, source-only
    cleanup (`cleanup_hdr_source`), strict external-file protection, and memory-bounded
    cancellable `batch_reexport_captures()`.
"""

from .storage import (
    HDR_PROJECT_MANIFEST_SCHEMA_VERSION,
    PENDING_EXPORT_RECEIPT_SCHEMA_VERSION,
    PROJECT_UPDATE_TX_SCHEMA_VERSION,
    HistoryReceiptPersistenceError,
    PermanentRedactionPersistenceError,
    ProjectRollbackError,
    ProjectTransactionError,
    ProjectTransactionUnresolvedError,
    HistoryDatabaseOperationalError,
    UnsafeHistoryPathError,
    ProjectUpdateTransactionJournal,
    PendingHistoryExportReceipt,
    PendingExportReconciliationReport,
    HISTORY_AQUA_THEMES,
    HISTORY_CATEGORY_FILTERS,
    HISTORY_SCHEMA_VERSION,
    HISTORY_VIEW_MODES,
    VALID_BATCH_CONFLICT_POLICIES,
    VALID_HISTORY_MODES,
    VALID_HISTORY_SORT_MODES,
    BatchReExportItemResult,
    BatchReExportSummary,
    HdrHistoryProjectManifest,
    HistoryBatchReExportDialog,
    HistoryEntry,
    HistoryStorageStats,
    HistoryVariantInfo,
    HistoryWindow,
    ScreenshotHistoryStore,
    get_default_history_root,
    register_history_aqua_toolkit,
)

__all__ = [
    "BatchReExportItemResult",
    "BatchReExportSummary",
    "HDR_PROJECT_MANIFEST_SCHEMA_VERSION",
    "PENDING_EXPORT_RECEIPT_SCHEMA_VERSION",
    "PROJECT_UPDATE_TX_SCHEMA_VERSION",
    "HistoryReceiptPersistenceError",
    "PermanentRedactionPersistenceError",
    "ProjectRollbackError",
    "ProjectTransactionError",
    "ProjectTransactionUnresolvedError",
    "HistoryDatabaseOperationalError",
    "UnsafeHistoryPathError",
    "ProjectUpdateTransactionJournal",
    "PendingHistoryExportReceipt",
    "PendingExportReconciliationReport",
    "HISTORY_AQUA_THEMES",
    "HISTORY_CATEGORY_FILTERS",
    "HISTORY_SCHEMA_VERSION",
    "HISTORY_VIEW_MODES",
    "HdrHistoryProjectManifest",
    "HistoryBatchReExportDialog",
    "HistoryEntry",
    "HistoryStorageStats",
    "HistoryVariantInfo",
    "HistoryWindow",
    "ScreenshotHistoryStore",
    "VALID_BATCH_CONFLICT_POLICIES",
    "VALID_HISTORY_MODES",
    "VALID_HISTORY_SORT_MODES",
    "get_default_history_root",
    "register_history_aqua_toolkit",
]
