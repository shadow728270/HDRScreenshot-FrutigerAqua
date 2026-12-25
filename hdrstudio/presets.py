"""
Prismwake v0.3.0 (`HDR Studio`) — Preset System & Side-by-Side A/B Comparison (`hdrstudio.presets`)
====================================================================================================
Implements:
  1. Built-in factory HDR tone-mapping presets (`BUILTIN_FACTORY_PRESETS`):
       - `Natural / Balanced` (`natural_balanced`)
       - `Highlight Recovery` (`highlight_recovery`)
       - `High Contrast` (`high_contrast`)
       - `Soft Cinematic` (`soft_cinematic`)
       - `Bright UI and Text` (`bright_ui_and_text`)
     Built-in presets are immutable/read-only and protected against accidental deletion or overwrite.
  2. User Preset CRUD & Persistence (`HdrPresetStore`):
       - Create, rename, duplicate, delete user presets, and reset to factory defaults.
       - Versioned JSON schema (`PRESET_SCHEMA_VERSION = 1`) for both persistence and portable
         import/export (`export_presets_json`, `import_presets_json`).
       - Strict validation and safe clamping of all numeric/enum fields with zero `eval`/`exec`.
       - Atomic file writes via sibling `.tmp` + `os.replace`.
  3. Side-by-Side / Split-View A/B Comparison Controller (`ABComparisonController`):
       - Modes: `"single_a"`, `"single_b"`, `"split_ab"`.
       - Draggable split divider (`0.0` to `1.0`), parameter diff inspection (`get_parameter_diff`),
         `copy_a_to_b()`, `copy_b_to_a()`, `swap_a_and_b()`, optional linked Exposure EV, and
         preservation of both slots across mode switches.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .color_science import (
    DEFAULT_SDR_WHITE_SCALE,
    HdrValidationError,
    SCRGB_NOMINAL_UNIT_NITS,
    VALID_TONE_MAP_MODES,
)
from .document import ToneMapParameters


PRESET_SCHEMA_VERSION: int = 1

VALID_AB_VIEW_MODES: Tuple[str, ...] = ("single_a", "single_b", "split_ab")


@dataclass(frozen=True)
class HdrStudioPreset:
    """
    Represents a built-in or user-created HDR Studio tone-mapping preset.
    Note: `preserve_capture_white_scale=True` (default for factory presets) adapts `white_scale`
    to the capture's detected SDR reference white level when applied, unless the user explicitly
    pinned a custom `white_scale`.
    """
    preset_id: str
    name: str
    description: str
    parameters: ToneMapParameters
    is_builtin: bool = False
    preserve_capture_white_scale: bool = True
    schema_version: int = PRESET_SCHEMA_VERSION

    def apply_to_document_white_scale(self, capture_white_scale: float) -> ToneMapParameters:
        """
        Returns the `ToneMapParameters` for a capture with `capture_white_scale`, preserving
        the capture's detected SDR paper-white level when `preserve_capture_white_scale=True`.
        """
        if self.preserve_capture_white_scale and capture_white_scale > 0.1:
            return self.parameters.with_white_scale(capture_white_scale)
        return self.parameters.clamped()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "preset_id": str(self.preset_id),
            "name": str(self.name),
            "description": str(self.description),
            "is_builtin": bool(self.is_builtin),
            "preserve_capture_white_scale": bool(self.preserve_capture_white_scale),
            "parameters": self.parameters.clamped().to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, strict: bool = True) -> "HdrStudioPreset":
        if not isinstance(data, Mapping):
            raise HdrValidationError("Preset entry must be a JSON object / mapping.")
        ver = data.get("schema_version", PRESET_SCHEMA_VERSION)
        if not isinstance(ver, int) or isinstance(ver, bool) or ver < 1 or ver > PRESET_SCHEMA_VERSION:
            raise HdrValidationError(f"Unsupported preset schema_version: {ver!r}.")
        raw_name = data.get("name", "")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise HdrValidationError("Preset must have a non-empty string 'name'.")
        clean_name = raw_name.strip()[:80]
        raw_id = data.get("preset_id") or _slugify_preset_id(clean_name)
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise HdrValidationError("Preset must have a valid string 'preset_id'.")
        raw_desc = data.get("description", "")
        if not isinstance(raw_desc, str):
            if strict:
                raise HdrValidationError("Preset 'description' must be a string.")
            raw_desc = ""
        raw_params = data.get("parameters")
        if not isinstance(raw_params, Mapping):
            raise HdrValidationError("Preset must contain a 'parameters' object.")
        params = ToneMapParameters.from_dict(raw_params, strict=strict).clamped()
        preserve_ws = bool(data.get("preserve_capture_white_scale", False))
        return cls(
            preset_id=raw_id.strip(),
            name=clean_name,
            description=raw_desc.strip()[:240],
            parameters=params,
            is_builtin=False,
            preserve_capture_white_scale=preserve_ws,
            schema_version=PRESET_SCHEMA_VERSION,
        )


def _slugify_preset_id(name: str) -> str:
    chars = []
    for ch in name.strip().lower():
        if ch.isalnum():
            chars.append(ch)
        elif ch in (" ", "-", "_", "/"):
            if not chars or chars[-1] != "_":
                chars.append("_")
    slug = "".join(chars).strip("_")
    return slug or "user_preset"


BUILTIN_FACTORY_PRESETS: Tuple[HdrStudioPreset, ...] = (
    HdrStudioPreset(
        preset_id="natural_balanced",
        name="Natural / Balanced",
        description="Accurate 1:1 SDR color below the knee with smooth rational highlight shoulder compression.",
        parameters=ToneMapParameters(
            white_scale=DEFAULT_SDR_WHITE_SCALE,
            mode="sdr_exact_knee",
            knee_start=0.80,
            max_headroom=6.0,
            exposure_ev=0.0,
            contrast=1.00,
            midtone_balance=0.0,
            saturation=1.00,
            highlight_desaturation=0.10,
            highlights=0.0,
            shadows=0.0,
        ),
        is_builtin=True,
        preserve_capture_white_scale=True,
    ),
    HdrStudioPreset(
        preset_id="highlight_recovery",
        name="Highlight Recovery",
        description="BT.2390 Hermite knee roll-off and extended headroom to recover bright specular and sky detail.",
        parameters=ToneMapParameters(
            white_scale=DEFAULT_SDR_WHITE_SCALE,
            mode="bt2390_eetf",
            knee_start=0.68,
            max_headroom=10.0,
            exposure_ev=-0.25,
            contrast=1.02,
            midtone_balance=5.0,
            saturation=0.98,
            highlight_desaturation=0.35,
            highlights=65.0,
            shadows=15.0,
        ),
        is_builtin=True,
        preserve_capture_white_scale=True,
    ),
    HdrStudioPreset(
        preset_id="high_contrast",
        name="High Contrast",
        description="Crisp tonal separation around mid-grey with deeper shadows and punchy chroma.",
        parameters=ToneMapParameters(
            white_scale=DEFAULT_SDR_WHITE_SCALE,
            mode="sdr_exact_knee",
            knee_start=0.84,
            max_headroom=6.0,
            exposure_ev=0.10,
            contrast=1.32,
            midtone_balance=0.0,
            saturation=1.12,
            highlight_desaturation=0.15,
            highlights=-20.0,
            shadows=-15.0,
        ),
        is_builtin=True,
        preserve_capture_white_scale=True,
    ),
    HdrStudioPreset(
        preset_id="soft_cinematic",
        name="Soft Cinematic",
        description="Gentle ACES filmic shoulder with lifted shadows, smooth highlight desaturation, and warm balance.",
        parameters=ToneMapParameters(
            white_scale=DEFAULT_SDR_WHITE_SCALE,
            mode="aces_filmic",
            knee_start=0.76,
            max_headroom=8.0,
            exposure_ev=0.05,
            contrast=0.92,
            midtone_balance=10.0,
            saturation=0.94,
            highlight_desaturation=0.40,
            highlights=35.0,
            shadows=25.0,
        ),
        is_builtin=True,
        preserve_capture_white_scale=True,
    ),
    HdrStudioPreset(
        preset_id="bright_ui_and_text",
        name="Bright UI and Text",
        description="Optimized for desktop UI, code, and HUD readability with boosted paper-white clarity.",
        parameters=ToneMapParameters(
            white_scale=DEFAULT_SDR_WHITE_SCALE,
            mode="sdr_exact_knee",
            knee_start=0.82,
            max_headroom=6.0,
            boost_sdr_whites=True,
            exposure_ev=0.25,
            contrast=1.08,
            midtone_balance=18.0,
            saturation=1.04,
            highlight_desaturation=0.10,
            highlights=25.0,
            shadows=20.0,
        ),
        is_builtin=True,
        preserve_capture_white_scale=True,
    ),
)

BUILTIN_PRESET_BY_ID: Dict[str, HdrStudioPreset] = {
    p.preset_id: p for p in BUILTIN_FACTORY_PRESETS
}
BUILTIN_PRESET_BY_NAME_LOWER: Dict[str, HdrStudioPreset] = {
    p.name.lower(): p for p in BUILTIN_FACTORY_PRESETS
}


class HdrPresetStore:
    """
    Thread-safe manager for built-in factory presets and persistent user presets.
    Protects built-in presets from accidental overwrite or deletion and persists user
    presets atomically to JSON.
    """

    def __init__(self, storage_path: Optional[Path | str] = None) -> None:
        self._lock = threading.RLock()
        self._storage_path: Optional[Path] = (
            Path(storage_path).expanduser() if storage_path is not None else None
        )
        self._user_presets: Dict[str, HdrStudioPreset] = {}
        self._default_studio_preset_id: str = "natural_balanced"
        self._default_sdr_export_preset_id: str = "natural_balanced"
        if self._storage_path is not None and self._storage_path.is_file():
            try:
                self.load_from_disk()
            except Exception:
                # Corrupted user file falls back cleanly to factory defaults without crashing
                self._user_presets.clear()

    @property
    def storage_path(self) -> Optional[Path]:
        return self._storage_path

    @property
    def default_studio_preset_id(self) -> str:
        with self._lock:
            return self._default_studio_preset_id

    @property
    def default_sdr_export_preset_id(self) -> str:
        with self._lock:
            return self._default_sdr_export_preset_id

    def set_default_studio_preset(self, preset_id_or_name: str) -> HdrStudioPreset:
        with self._lock:
            p = self.get_preset(preset_id_or_name)
            if p is None:
                raise HdrValidationError(f"Unknown preset {preset_id_or_name!r}.")
            self._default_studio_preset_id = p.preset_id
            self._save_if_configured()
            return p

    def set_default_sdr_export_preset(self, preset_id_or_name: str) -> HdrStudioPreset:
        with self._lock:
            p = self.get_preset(preset_id_or_name)
            if p is None:
                raise HdrValidationError(f"Unknown preset {preset_id_or_name!r}.")
            self._default_sdr_export_preset_id = p.preset_id
            self._save_if_configured()
            return p

    def list_builtin_presets(self) -> List[HdrStudioPreset]:
        return list(BUILTIN_FACTORY_PRESETS)

    def list_user_presets(self) -> List[HdrStudioPreset]:
        with self._lock:
            return list(self._user_presets.values())

    def list_all_presets(self) -> List[HdrStudioPreset]:
        with self._lock:
            return list(BUILTIN_FACTORY_PRESETS) + list(self._user_presets.values())

    def get_preset(self, preset_id_or_name: str) -> Optional[HdrStudioPreset]:
        key = str(preset_id_or_name or "").strip()
        if not key:
            return None
        key_lower = key.lower()
        with self._lock:
            if key in BUILTIN_PRESET_BY_ID:
                return BUILTIN_PRESET_BY_ID[key]
            if key_lower in BUILTIN_PRESET_BY_NAME_LOWER:
                return BUILTIN_PRESET_BY_NAME_LOWER[key_lower]
            if key in self._user_presets:
                return self._user_presets[key]
            for up in self._user_presets.values():
                if up.name.lower() == key_lower:
                    return up
        return None

    def save_user_preset(
        self,
        name: str,
        parameters: ToneMapParameters,
        *,
        description: str = "",
        preserve_capture_white_scale: bool = False,
        allow_overwrite_user: bool = True,
    ) -> HdrStudioPreset:
        """
        Creates or updates a custom user preset.
        Raises `HdrValidationError` if `name` collides with a built-in factory preset.
        """
        clean_name = str(name or "").strip()
        if not clean_name:
            raise HdrValidationError("Preset name cannot be empty.")
        if (
            clean_name.lower() in BUILTIN_PRESET_BY_NAME_LOWER
            or _slugify_preset_id(clean_name) in BUILTIN_PRESET_BY_ID
        ):
            raise HdrValidationError(
                f"Cannot overwrite built-in factory preset '{clean_name}'. Choose a custom preset name."
            )

        with self._lock:
            existing = self.get_preset(clean_name)
            if existing is not None:
                if existing.is_builtin:
                    raise HdrValidationError(
                        f"Cannot overwrite built-in factory preset '{existing.name}'."
                    )
                if not allow_overwrite_user:
                    raise HdrValidationError(f"User preset '{clean_name}' already exists.")
                pid = existing.preset_id
            else:
                base_id = f"user_{_slugify_preset_id(clean_name)}"
                pid = base_id
                seq = 1
                while pid in self._user_presets or pid in BUILTIN_PRESET_BY_ID:
                    pid = f"{base_id}_{seq}"
                    seq += 1

            preset = HdrStudioPreset(
                preset_id=pid,
                name=clean_name[:80],
                description=str(description or "").strip()[:240],
                parameters=parameters.clamped(),
                is_builtin=False,
                preserve_capture_white_scale=bool(preserve_capture_white_scale),
                schema_version=PRESET_SCHEMA_VERSION,
            )
            self._user_presets[pid] = preset
            self._save_if_configured()
            return preset

    def rename_user_preset(self, preset_id_or_name: str, new_name: str) -> HdrStudioPreset:
        clean_new = str(new_name or "").strip()
        if not clean_new:
            raise HdrValidationError("New preset name cannot be empty.")
        if (
            clean_new.lower() in BUILTIN_PRESET_BY_NAME_LOWER
            or _slugify_preset_id(clean_new) in BUILTIN_PRESET_BY_ID
        ):
            raise HdrValidationError(
                f"Cannot rename preset to reserved factory preset name '{clean_new}'."
            )
        with self._lock:
            target = self.get_preset(preset_id_or_name)
            if target is None:
                raise HdrValidationError(f"Preset {preset_id_or_name!r} not found.")
            if target.is_builtin:
                raise HdrValidationError(f"Built-in preset '{target.name}' is read-only and cannot be renamed.")
            collision = self.get_preset(clean_new)
            if collision is not None and collision.preset_id != target.preset_id:
                raise HdrValidationError(f"Another preset named '{clean_new}' already exists.")
            updated = replace(target, name=clean_new[:80])
            self._user_presets[target.preset_id] = updated
            self._save_if_configured()
            return updated

    def duplicate_preset(
        self,
        source_id_or_name: str,
        *,
        new_name: Optional[str] = None,
    ) -> HdrStudioPreset:
        with self._lock:
            src = self.get_preset(source_id_or_name)
            if src is None:
                raise HdrValidationError(f"Source preset {source_id_or_name!r} not found.")
            base_name = (new_name or f"{src.name} Copy").strip()
            cand_name = base_name
            counter = 2
            while self.get_preset(cand_name) is not None:
                cand_name = f"{base_name} {counter}"
                counter += 1
            return self.save_user_preset(
                cand_name,
                src.parameters,
                description=src.description,
                preserve_capture_white_scale=src.preserve_capture_white_scale,
            )

    def delete_user_preset(self, preset_id_or_name: str) -> bool:
        with self._lock:
            target = self.get_preset(preset_id_or_name)
            if target is None:
                return False
            if target.is_builtin:
                raise HdrValidationError(
                    f"Built-in factory preset '{target.name}' is protected and cannot be deleted."
                )
            self._user_presets.pop(target.preset_id, None)
            if self._default_studio_preset_id == target.preset_id:
                self._default_studio_preset_id = "natural_balanced"
            if self._default_sdr_export_preset_id == target.preset_id:
                self._default_sdr_export_preset_id = "natural_balanced"
            self._save_if_configured()
            return True

    def reset_to_factory_defaults(self) -> None:
        """Clears custom user presets and restores default factory preset bindings."""
        with self._lock:
            self._user_presets.clear()
            self._default_studio_preset_id = "natural_balanced"
            self._default_sdr_export_preset_id = "natural_balanced"
            self._save_if_configured()

    def to_bundle_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "schema_version": PRESET_SCHEMA_VERSION,
                "default_studio_preset_id": self._default_studio_preset_id,
                "default_sdr_export_preset_id": self._default_sdr_export_preset_id,
                "user_presets": [p.to_dict() for p in self._user_presets.values()],
            }

    def export_presets_json(
        self,
        target_path: Optional[Path | str] = None,
        *,
        preset_ids: Optional[Sequence[str]] = None,
    ) -> str:
        """
        Serializes user presets (or selected `preset_ids`) into a schema-versioned JSON string,
        and atomically writes it to `target_path` if provided.
        """
        with self._lock:
            if preset_ids is not None:
                selected: List[HdrStudioPreset] = []
                for pid in preset_ids:
                    p = self.get_preset(pid)
                    if p is not None:
                        selected.append(replace(p, is_builtin=False))
            else:
                selected = list(self._user_presets.values())

            payload = {
                "schema_version": PRESET_SCHEMA_VERSION,
                "exported_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "default_studio_preset_id": self._default_studio_preset_id,
                "default_sdr_export_preset_id": self._default_sdr_export_preset_id,
                "user_presets": [p.to_dict() for p in selected],
            }
            json_str = json.dumps(payload, indent=2, sort_keys=True)
            if target_path is not None:
                _atomic_write_text(Path(target_path).expanduser(), json_str)
            return json_str

    def import_presets_json(
        self,
        json_source: Path | str,
        *,
        overwrite_existing_user: bool = False,
        strict: bool = True,
    ) -> List[HdrStudioPreset]:
        """
        Imports user presets from either a JSON file path or raw JSON string.
        Strictly validates schema version and field types; never overwrites built-in presets.
        """
        raw_text: str
        if isinstance(json_source, Path):
            raw_text = json_source.expanduser().read_text(encoding="utf-8")
        else:
            s = str(json_source)
            if s.lstrip().startswith("{"):
                raw_text = s
            else:
                p = Path(s).expanduser()
                if p.is_file():
                    raw_text = p.read_text(encoding="utf-8")
                else:
                    raw_text = s

        try:
            data = json.loads(raw_text)
        except Exception as exc:
            raise HdrValidationError(f"Invalid preset JSON syntax: {exc}") from exc

        if not isinstance(data, Mapping):
            raise HdrValidationError("Preset JSON root must be a JSON object.")

        ver = data.get("schema_version")
        if ver != PRESET_SCHEMA_VERSION:
            raise HdrValidationError(
                f"Unsupported preset bundle schema_version={ver!r}; expected {PRESET_SCHEMA_VERSION}."
            )

        raw_list = data.get("user_presets")
        if not isinstance(raw_list, list):
            raise HdrValidationError("Preset bundle must contain a 'user_presets' list.")

        parsed_list: List[HdrStudioPreset] = [
            HdrStudioPreset.from_dict(item, strict=strict) for item in raw_list
        ]

        imported: List[HdrStudioPreset] = []
        with self._lock:
            for item in parsed_list:
                target_name = item.name
                # Never overwrite a built-in preset name
                if (
                    target_name.lower() in BUILTIN_PRESET_BY_NAME_LOWER
                    or _slugify_preset_id(target_name) in BUILTIN_PRESET_BY_ID
                ):
                    target_name = f"{target_name} (Imported)"
                existing = self.get_preset(target_name)
                if existing is not None and not overwrite_existing_user:
                    base_name = target_name
                    seq = 2
                    while self.get_preset(target_name) is not None:
                        target_name = f"{base_name} ({seq})"
                        seq += 1
                saved = self.save_user_preset(
                    target_name,
                    item.parameters,
                    description=item.description,
                    preserve_capture_white_scale=item.preserve_capture_white_scale,
                    allow_overwrite_user=True,
                )
                imported.append(saved)
        return imported

    def load_from_disk(self) -> None:
        with self._lock:
            if self._storage_path is None or not self._storage_path.is_file():
                return
            text = self._storage_path.read_text(encoding="utf-8")
            data = json.loads(text)
            if not isinstance(data, Mapping) or data.get("schema_version") != PRESET_SCHEMA_VERSION:
                raise HdrValidationError("Invalid preset store schema on disk.")
            self._user_presets.clear()
            for raw_p in data.get("user_presets", []):
                p = HdrStudioPreset.from_dict(raw_p, strict=False)
                if p.preset_id not in BUILTIN_PRESET_BY_ID and p.name.lower() not in BUILTIN_PRESET_BY_NAME_LOWER:
                    self._user_presets[p.preset_id] = p
            def_studio = str(data.get("default_studio_preset_id", "natural_balanced"))
            def_sdr = str(data.get("default_sdr_export_preset_id", "natural_balanced"))
            if self.get_preset(def_studio) is not None:
                self._default_studio_preset_id = self.get_preset(def_studio).preset_id  # type: ignore[union-attr]
            if self.get_preset(def_sdr) is not None:
                self._default_sdr_export_preset_id = self.get_preset(def_sdr).preset_id  # type: ignore[union-attr]

    def _save_if_configured(self) -> None:
        if self._storage_path is not None:
            payload = json.dumps(self.to_bundle_dict(), indent=2, sort_keys=True)
            _atomic_write_text(self._storage_path, payload)


def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / (
        f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.{time.perf_counter_ns()}.tmp"
    )
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(str(tmp_path), str(target_path))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class ABComparisonController:
    """
    Manages Side-by-Side / Split-View A/B comparison state for HDR Studio:
      - View modes: `"single_a"`, `"single_b"`, `"split_ab"`.
      - Holds independent `params_a` / `preset_a_name` and `params_b` / `preset_b_name`
        for the same underlying `HdrCaptureDocument`.
      - Supports draggable split ratio (`0.0` to `1.0`), `copy_a_to_b()`, `copy_b_to_a()`,
        `swap_a_and_b()`, optional linked Exposure EV, and numeric parameter diff readout.
    """

    def __init__(
        self,
        initial_params_a: Optional[ToneMapParameters] = None,
        initial_params_b: Optional[ToneMapParameters] = None,
        *,
        preset_a_name: str = "Natural / Balanced",
        preset_b_name: str = "Highlight Recovery",
        view_mode: str = "single_a",
        split_ratio: float = 0.50,
        link_exposure: bool = False,
    ) -> None:
        base_a = (initial_params_a or BUILTIN_PRESET_BY_ID["natural_balanced"].parameters).clamped()
        if initial_params_b is not None:
            base_b = initial_params_b.clamped()
        else:
            base_b = (
                BUILTIN_PRESET_BY_ID["highlight_recovery"]
                .apply_to_document_white_scale(base_a.white_scale)
            )
        self._params_a: ToneMapParameters = base_a
        self._params_b: ToneMapParameters = base_b
        self._preset_a_name: str = str(preset_a_name)
        self._preset_b_name: str = str(preset_b_name)
        self._view_mode: str = view_mode if view_mode in VALID_AB_VIEW_MODES else "single_a"
        self._split_ratio: float = float(np.clip(split_ratio, 0.0, 1.0))
        self._link_exposure: bool = bool(link_exposure)
        self._active_slot: str = "B" if self._view_mode == "single_b" else "A"

    @property
    def view_mode(self) -> str:
        return self._view_mode

    @property
    def split_ratio(self) -> float:
        return self._split_ratio

    @property
    def link_exposure(self) -> bool:
        return self._link_exposure

    @property
    def active_slot(self) -> str:
        return self._active_slot

    @property
    def params_a(self) -> ToneMapParameters:
        return self._params_a

    @property
    def params_b(self) -> ToneMapParameters:
        return self._params_b

    @property
    def preset_a_name(self) -> str:
        return self._preset_a_name

    @property
    def preset_b_name(self) -> str:
        return self._preset_b_name

    @property
    def active_params(self) -> ToneMapParameters:
        return self._params_b if self._active_slot == "B" else self._params_a

    def set_view_mode(self, mode: str) -> str:
        norm = str(mode or "single_a").strip().lower()
        if norm not in VALID_AB_VIEW_MODES:
            raise HdrValidationError(
                f"Invalid A/B view mode {mode!r}; expected one of {VALID_AB_VIEW_MODES}."
            )
        self._view_mode = norm
        if norm == "single_a":
            self._active_slot = "A"
        elif norm == "single_b":
            self._active_slot = "B"
        return self._view_mode

    def set_active_slot(self, slot: str) -> str:
        s = str(slot or "A").strip().upper()
        if s not in ("A", "B"):
            raise HdrValidationError(f"Invalid A/B slot {slot!r}; expected 'A' or 'B'.")
        self._active_slot = s
        return self._active_slot

    def set_split_ratio(self, ratio: float) -> float:
        if not math.isfinite(float(ratio)):
            return self._split_ratio
        self._split_ratio = float(np.clip(float(ratio), 0.0, 1.0))
        return self._split_ratio

    def set_link_exposure(self, linked: bool) -> None:
        self._link_exposure = bool(linked)
        if self._link_exposure:
            if self._active_slot == "A":
                self._params_b = self._params_b.with_changes(exposure_ev=self._params_a.exposure_ev)
            else:
                self._params_a = self._params_a.with_changes(exposure_ev=self._params_b.exposure_ev)

    def restore_state(
        self,
        *,
        params_a: ToneMapParameters,
        preset_a_name: str,
        params_b: ToneMapParameters,
        preset_b_name: str,
        link_exposure: Optional[bool] = None,
        active_slot: Optional[str] = None,
        view_mode: Optional[str] = None,
    ) -> None:
        """Restores both A/B slots atomically without link-exposure cross-overwrite."""
        self._params_a = params_a.clamped()
        self._preset_a_name = str(preset_a_name)
        self._params_b = params_b.clamped()
        self._preset_b_name = str(preset_b_name)
        if link_exposure is not None:
            self._link_exposure = bool(link_exposure)
        if view_mode is not None and str(view_mode).strip().lower() in VALID_AB_VIEW_MODES:
            self._view_mode = str(view_mode).strip().lower()
        if active_slot is not None and str(active_slot).strip().upper() in ("A", "B"):
            self._active_slot = str(active_slot).strip().upper()

    def set_slot_params(
        self,
        slot: str,
        params: ToneMapParameters,
        *,
        preset_name: Optional[str] = None,
    ) -> ToneMapParameters:
        s = str(slot or "A").strip().upper()
        clamped = params.clamped()
        if s == "A":
            self._params_a = clamped
            if preset_name is not None:
                self._preset_a_name = str(preset_name)
            if self._link_exposure:
                self._params_b = self._params_b.with_changes(exposure_ev=clamped.exposure_ev)
            return self._params_a
        elif s == "B":
            self._params_b = clamped
            if preset_name is not None:
                self._preset_b_name = str(preset_name)
            if self._link_exposure:
                self._params_a = self._params_a.with_changes(exposure_ev=clamped.exposure_ev)
            return self._params_b
        else:
            raise HdrValidationError(f"Invalid slot {slot!r}; expected 'A' or 'B'.")

    def apply_preset_to_slot(
        self,
        slot: str,
        preset: HdrStudioPreset,
        *,
        capture_white_scale: Optional[float] = None,
    ) -> ToneMapParameters:
        ws = (
            capture_white_scale
            if capture_white_scale is not None
            else (self._params_a.white_scale if slot.upper() == "A" else self._params_b.white_scale)
        )
        applied = preset.apply_to_document_white_scale(ws)
        return self.set_slot_params(slot, applied, preset_name=preset.name)

    def copy_a_to_b(self) -> ToneMapParameters:
        self._params_b = self._params_a.clamped()
        self._preset_b_name = self._preset_a_name
        return self._params_b

    def copy_b_to_a(self) -> ToneMapParameters:
        self._params_a = self._params_b.clamped()
        self._preset_a_name = self._preset_b_name
        return self._params_a

    def swap_a_and_b(self) -> Tuple[ToneMapParameters, ToneMapParameters]:
        self._params_a, self._params_b = self._params_b, self._params_a
        self._preset_a_name, self._preset_b_name = self._preset_b_name, self._preset_a_name
        return self._params_a, self._params_b

    def get_parameter_diff(self) -> Dict[str, Tuple[Any, Any]]:
        """Returns a dictionary of parameters that differ between Slot A and Slot B."""
        return self._params_a.diff(self._params_b)

    def format_diff_summary(self) -> str:
        diffs = self.get_parameter_diff()
        if not diffs:
            return f"A ({self._preset_a_name}) == B ({self._preset_b_name}) [Identical]"
        parts: List[str] = []
        for k, (va, vb) in diffs.items():
            if k == "white_scale":
                continue
            parts.append(f"{k}: A={va} vs B={vb}")
        return f"A ({self._preset_a_name}) vs B ({self._preset_b_name}) — " + ", ".join(parts)

    def compose_preview_frame(
        self,
        rgb_a: np.ndarray,
        rgb_b: Optional[np.ndarray] = None,
        *,
        draw_divider: bool = True,
        divider_color: Tuple[int, int, int] = (0, 229, 255),
    ) -> Tuple[np.ndarray, int]:
        """
        Composes the active viewport frame (`uint8` RGB `(H, W, 3)`) and returns
        `(composed_rgb, split_x_px)`:
          - `"single_a"`: returns a copy of `rgb_a` and `split_x_px = W`.
          - `"single_b"`: returns a copy of `rgb_b` (or `rgb_a` if None) and `split_x_px = 0`.
          - `"split_ab"`: left `[0 : split_x_px]` shows Preset A (`rgb_a`), right `[split_x_px : W]`
            shows Preset B (`rgb_b`), with an optional Aqua cyan divider line at `split_x_px`.
        """
        arr_a = np.ascontiguousarray(rgb_a[:, :, :3], dtype=np.uint8)
        h, w = int(arr_a.shape[0]), int(arr_a.shape[1])
        if self._view_mode == "single_a" or rgb_b is None:
            return arr_a.copy(), w
        arr_b = np.ascontiguousarray(rgb_b[:, :, :3], dtype=np.uint8)
        if arr_b.shape != arr_a.shape:
            raise HdrValidationError(
                f"A/B preview shape mismatch: A={arr_a.shape} vs B={arr_b.shape}."
            )
        if self._view_mode == "single_b":
            return arr_b.copy(), 0

        split_x = int(round(self._split_ratio * float(w)))
        split_x = max(0, min(w, split_x))
        out = np.empty_like(arr_a)
        if split_x > 0:
            out[:, :split_x, :] = arr_a[:, :split_x, :]
        if split_x < w:
            out[:, split_x:, :] = arr_b[:, split_x:, :]
        if draw_divider and 0 < split_x < w:
            x_lo = max(0, split_x - 1)
            x_hi = min(w, split_x + 1)
            out[:, x_lo:x_hi, 0] = divider_color[0]
            out[:, x_lo:x_hi, 1] = divider_color[1]
            out[:, x_lo:x_hi, 2] = divider_color[2]
        return out, split_x
