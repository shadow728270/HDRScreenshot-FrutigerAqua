"""
Prismwake v0.3.0 (`HDR Studio`) — Native Windows WIC JPEG XR (`.jxr`) Codec & Verification (`hdrstudio.jxr_wic`)
=================================================================================================================
Implements HDR JPEG XR (`.jxr` / HD Photo / Windows Media Photo) encoding, decoding, capability
probing, and post-write round-trip verification:
  - Native Windows Imaging Component (`WIC`) implementation via `ctypes` COM vtables:
      * `CLSID_WICImagingFactory` / `CLSID_WICImagingFactory2`
      * `GUID_ContainerFormatWmp` (`{57a37caa-367a-4540-916b-f183c5093a4b}`)
      * Negotiates genuine floating-point HDR WIC pixel formats:
          - `GUID_WICPixelFormat64bppRGBAHalf` (IEEE 754 float16 RGBA, 8 bytes/px)
          - `GUID_WICPixelFormat128bppRGBAFloat` (IEEE 754 float32 RGBA, 16 bytes/px)
          - `GUID_WICPixelFormat64bppRGBHalf` (IEEE 754 float16 RGB+pad, 8 bytes/px)
          - `GUID_WICPixelFormat48bppRGBHalf` (IEEE 754 float16 RGB, 6 bytes/px)
          - `GUID_WICPixelFormat96bppRGBFloat` (IEEE 754 float32 RGB, 12 bytes/px)
  - Strict Anti-Downgrade & Zero Mock-Fallback Enforcement (P0-B):
      * Production paths (`get_active_jxr_backend()`, `is_jxr_codec_available()`, `write_jxr_atomic()`)
        NEVER fall back to a mock container on any OS.
      * `Win32NativeWicJxrBackend.probe_capabilities()` validates more than factory creation: it
        executes a real 4x4 floating-point HDR (`> 1.0` scRGB) WIC encode + decode round-trip probe
        confirming encoder creation, `SetPixelFormat` float negotiation, decoder readback, and
        survival of HDR peak values `> 1.0`.
      * On Linux or on Windows systems without functional floating-point WIC JXR support,
        `is_jxr_codec_available()` returns `False` and `.jxr` export refuses with
        `JxrCodecUnavailableError` while keeping OpenEXR (`.exr`) and SDR PNG (`.png`) active.
      * `ReferenceFloatJxrContainerBackend` is strictly **test-only** (`is_mock_test_backend = True`).
        It is never selected automatically and is rejected by `write_jxr_atomic()` unless the caller
        explicitly passes `allow_mock_test_backend=True` in unit tests.
"""

from __future__ import annotations

import ctypes
from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional, Protocol, Sequence, Tuple
import zlib

import numpy as np

from .color_science import (
    DEFAULT_SDR_WHITE_SCALE,
    HdrValidationError,
    SCRGB_COLOR_SPACE_ID,
    SCRGB_NOMINAL_UNIT_NITS,
    SdrSourceCannotExportHdrError,
    sanitize_scrgb_buffer,
    validate_genuine_hdr_source,
)


class JxrCodecError(RuntimeError):
    """Base error raised when JPEG XR (`.jxr`) encoding, decoding, or verification fails."""


class JxrCodecUnavailableError(JxrCodecError):
    """Raised when a genuine Windows WIC floating-point JPEG XR encoder/decoder is unavailable."""


class JxrFormatNegotiationError(JxrCodecError):
    """
    Raised when `IWICBitmapFrameEncode::SetPixelFormat` refuses floating-point HDR formats
    or silently downgrades to an 8-bit/integer SDR pixel format.
    """


class JxrGUID(ctypes.Structure):
    """Standard Windows 128-bit COM GUID / CLSID / IID structure."""
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_uint8 * 8),
    ]

    @classmethod
    def from_hex_string(cls, guid_str: str) -> "JxrGUID":
        s = guid_str.strip().strip("{}").replace("-", "")
        if len(s) != 32:
            raise ValueError(f"Invalid GUID string: {guid_str!r}")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4_bytes = bytes.fromhex(s[16:32])
        d4 = (ctypes.c_uint8 * 8)(*d4_bytes)
        return cls(d1, d2, d3, d4)

    def to_canonical_string(self) -> str:
        b = bytes(self.Data4)
        return (
            f"{{{self.Data1:08x}-{self.Data2:04x}-{self.Data3:04x}-"
            f"{b[0]:02x}{b[1]:02x}-{b[2]:02x}{b[3]:02x}{b[4]:02x}{b[5]:02x}{b[6]:02x}{b[7]:02x}}}"
        ).lower()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, JxrGUID):
            return False
        return self.to_canonical_string() == other.to_canonical_string()

    def __hash__(self) -> int:
        return hash(self.to_canonical_string())


# Standard WIC CLSIDs, IIDs, Container Formats, and PixelFormat GUIDs
CLSID_WICImagingFactory = JxrGUID.from_hex_string("{cacaf262-9370-4615-a13b-9f5539da4c0a}")
CLSID_WICImagingFactory2 = JxrGUID.from_hex_string("{317d06e8-5f24-433d-bdf7-79ce68d8abc2}")
IID_IWICImagingFactory = JxrGUID.from_hex_string("{ec5ec8a9-c395-4314-9c77-54d7a935ff70}")
GUID_ContainerFormatWmp = JxrGUID.from_hex_string("{57a37caa-367a-4540-916b-f183c5093a4b}")
CLSID_WICWmpEncoder = JxrGUID.from_hex_string("{ac4ce3cb-e1c1-44cd-8215-5a1665509ec2}")
CLSID_WICWmpDecoder = JxrGUID.from_hex_string("{a26cec36-234c-4950-ae16-e34aace71d0d}")

# Genuine HDR Floating-Point WIC Pixel Formats (IEEE 754 float16 / float32)
GUID_WICPixelFormat64bppRGBAHalf = "{6fddc324-4e03-4bfe-b185-3d77768dc93a}"
GUID_WICPixelFormat128bppRGBAFloat = "{6fddc324-4e03-4bfe-b185-3d77768dc919}"
GUID_WICPixelFormat64bppRGBHalf = "{6fddc324-4e03-4bfe-b185-3d77768dc942}"
GUID_WICPixelFormat48bppRGBHalf = "{6fddc324-4e03-4bfe-b185-3d77768dc93b}"
GUID_WICPixelFormat96bppRGBFloat = "{6fddc324-4e03-4bfe-b185-3d77768dc940}"

# Known 8-bit SDR WIC Pixel Formats that MUST be rejected if SetPixelFormat downgrades to them
GUID_WICPixelFormat24bppBGR = "{6fddc324-4e03-4bfe-b185-3d77768dc90c}"
GUID_WICPixelFormat24bppRGB = "{6fddc324-4e03-4bfe-b185-3d77768dc90d}"
GUID_WICPixelFormat32bppBGR = "{6fddc324-4e03-4bfe-b185-3d77768dc90e}"
GUID_WICPixelFormat32bppBGRA = "{6fddc324-4e03-4bfe-b185-3d77768dc90f}"
GUID_WICPixelFormat32bppRGBA = "{f5c7ad2d-6a8d-43dd-a7a8-a29935261ae9}"


@dataclass(frozen=True)
class WicPixelFormatSpec:
    guid_str: str
    name: str
    dtype_str: str          # "float16" or "float32"
    channels: int           # 3 or 4
    bytes_per_pixel: int
    is_hdr_float: bool = True


HDR_WIC_FLOAT_PIXEL_FORMATS: Dict[str, WicPixelFormatSpec] = {
    GUID_WICPixelFormat64bppRGBAHalf: WicPixelFormatSpec(
        guid_str=GUID_WICPixelFormat64bppRGBAHalf,
        name="WICPixelFormat64bppRGBAHalf",
        dtype_str="float16",
        channels=4,
        bytes_per_pixel=8,
        is_hdr_float=True,
    ),
    GUID_WICPixelFormat128bppRGBAFloat: WicPixelFormatSpec(
        guid_str=GUID_WICPixelFormat128bppRGBAFloat,
        name="WICPixelFormat128bppRGBAFloat",
        dtype_str="float32",
        channels=4,
        bytes_per_pixel=16,
        is_hdr_float=True,
    ),
    GUID_WICPixelFormat64bppRGBHalf: WicPixelFormatSpec(
        guid_str=GUID_WICPixelFormat64bppRGBHalf,
        name="WICPixelFormat64bppRGBHalf",
        dtype_str="float16",
        channels=4,
        bytes_per_pixel=8,
        is_hdr_float=True,
    ),
    GUID_WICPixelFormat48bppRGBHalf: WicPixelFormatSpec(
        guid_str=GUID_WICPixelFormat48bppRGBHalf,
        name="WICPixelFormat48bppRGBHalf",
        dtype_str="float16",
        channels=3,
        bytes_per_pixel=6,
        is_hdr_float=True,
    ),
    GUID_WICPixelFormat96bppRGBFloat: WicPixelFormatSpec(
        guid_str=GUID_WICPixelFormat96bppRGBFloat,
        name="WICPixelFormat96bppRGBFloat",
        dtype_str="float32",
        channels=3,
        bytes_per_pixel=12,
        is_hdr_float=True,
    ),
}

SDR_WIC_8BIT_PIXEL_FORMATS: Dict[str, str] = {
    GUID_WICPixelFormat24bppBGR: "WICPixelFormat24bppBGR (8-bit SDR)",
    GUID_WICPixelFormat24bppRGB: "WICPixelFormat24bppRGB (8-bit SDR)",
    GUID_WICPixelFormat32bppBGR: "WICPixelFormat32bppBGR (8-bit SDR)",
    GUID_WICPixelFormat32bppBGRA: "WICPixelFormat32bppBGRA (8-bit SDR)",
    GUID_WICPixelFormat32bppRGBA: "WICPixelFormat32bppRGBA (8-bit SDR)",
}

JXR_UNAVAILABLE_ACTIONABLE_MESSAGE: str = (
    "Genuine Windows WIC floating-point JPEG XR (.jxr) codec is unavailable on this system. "
    "Prismwake never writes mock or 8-bit SDR files as .jxr. Please use HDR OpenEXR (.exr) or "
    "Dual HDR EXR + SDR PNG (.exr + .png) instead."
)


@dataclass(frozen=True)
class WicJxrCapabilityReport:
    """
    Detailed result of probing the system's genuine Windows WIC floating-point JPEG XR capability,
    including actual 4x4 HDR (> 1.0 scRGB) encode + decode round-trip verification.
    """
    available: bool
    platform: str
    is_mock_test_backend: bool
    encoder_container_guid: str = ""
    negotiated_encode_guid: str = ""
    negotiated_encode_format_name: str = ""
    decoded_pixel_format_guid: str = ""
    decoded_pixel_format_name: str = ""
    roundtrip_peak_scrgb: float = 0.0
    roundtrip_max_abs_error: float = 0.0
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def validate_negotiated_wic_pixel_format(
    requested_guid_str: str,
    negotiated_guid_str: str,
) -> WicPixelFormatSpec:
    """
    Verifies that the pixel format GUID returned by `IWICBitmapFrameEncode::SetPixelFormat`
    is a genuine IEEE 754 floating-point HDR pixel format (`float16` or `float32`).
    Immediately raises `JxrFormatNegotiationError` if the encoder downgraded to an 8-bit
    SDR format or any unrecognized non-float pixel format.
    """
    norm_neg = str(negotiated_guid_str or "").strip().lower()
    if not norm_neg.startswith("{"):
        norm_neg = f"{{{norm_neg}}}"
    if norm_neg in HDR_WIC_FLOAT_PIXEL_FORMATS:
        return HDR_WIC_FLOAT_PIXEL_FORMATS[norm_neg]
    if norm_neg in SDR_WIC_8BIT_PIXEL_FORMATS:
        sdr_label = SDR_WIC_8BIT_PIXEL_FORMATS[norm_neg]
        raise JxrFormatNegotiationError(
            f"WIC JPEG XR encoder silently downgraded requested HDR format {requested_guid_str} "
            f"to 8-bit SDR pixel format {sdr_label} ({norm_neg}). Refusing to write fake HDR .jxr file."
        )
    raise JxrFormatNegotiationError(
        f"WIC JPEG XR encoder negotiated unsupported non-HDR pixel format {norm_neg} "
        f"(requested {requested_guid_str})."
    )


def pack_scrgb_for_wic_format(
    scrgb_rgb: np.ndarray,
    spec: WicPixelFormatSpec,
) -> Tuple[bytes, int]:
    """
    Packs a sanitized `(H, W, 3)` linear-scRGB array into a contiguous scanline buffer matching
    `spec` (`64bppRGBAHalf`, `128bppRGBAFloat`, `48bppRGBHalf`, `96bppRGBFloat`, etc.) with
    alpha `1.0` where required. Returns `(raw_bytes, stride_bytes)`.
    """
    h, w = int(scrgb_rgb.shape[0]), int(scrgb_rgb.shape[1])
    target_dt = np.float16 if spec.dtype_str == "float16" else np.float32
    rgb_typed = np.ascontiguousarray(scrgb_rgb[:, :, :3], dtype=target_dt)

    if spec.channels == 4:
        rgba = np.empty((h, w, 4), dtype=target_dt)
        rgba[:, :, :3] = rgb_typed
        rgba[:, :, 3] = target_dt(1.0)
        packed = np.ascontiguousarray(rgba)
    else:
        packed = rgb_typed

    stride = w * spec.bytes_per_pixel
    return packed.tobytes(), stride


def unpack_scrgb_from_wic_format(
    raw_bytes: bytes,
    width: int,
    height: int,
    spec: WicPixelFormatSpec,
) -> np.ndarray:
    """
    Unpacks raw WIC floating-point scanline bytes back into a `(height, width, 3)` linear-scRGB
    `float32` NumPy array.
    """
    expected_len = int(width) * int(height) * int(spec.bytes_per_pixel)
    if len(raw_bytes) < expected_len:
        raise JxrCodecError(
            f"Truncated WIC JPEG XR pixel buffer: got {len(raw_bytes)} bytes, expected {expected_len}."
        )
    dt = np.float16 if spec.dtype_str == "float16" else np.float32
    arr = np.frombuffer(raw_bytes[:expected_len], dtype=dt).reshape(
        (int(height), int(width), int(spec.channels))
    )
    return np.ascontiguousarray(arr[:, :, :3], dtype=np.float32)


@dataclass(frozen=True)
class JxrDecodedImage:
    """
    Verified result of decoding a `.jxr` file from disk.
    """
    file_path: str
    width: int
    height: int
    pixel_format_guid: str
    pixel_format_name: str
    pixel_precision: str          # "float16" or "float32"
    rgb_pixels: np.ndarray        # (H, W, 3) float32 linear scRGB
    min_channel_value: float
    max_channel_value: float
    mean_luminance_nits: float
    peak_luminance_nits: float
    has_values_above_one: bool
    file_size_bytes: int
    sha256_hex: str
    backend_name: str
    is_mock_test_container: bool
    metadata: Dict[str, Any]

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "file_path": self.file_path,
            "width": int(self.width),
            "height": int(self.height),
            "pixel_format_guid": self.pixel_format_guid,
            "pixel_format_name": self.pixel_format_name,
            "pixel_precision": self.pixel_precision,
            "min_channel_value": round(float(self.min_channel_value), 6),
            "max_channel_value": round(float(self.max_channel_value), 6),
            "mean_luminance_nits": round(float(self.mean_luminance_nits), 2),
            "peak_luminance_nits": round(float(self.peak_luminance_nits), 2),
            "has_values_above_one": bool(self.has_values_above_one),
            "file_size_bytes": int(self.file_size_bytes),
            "sha256_hex": self.sha256_hex,
            "backend_name": self.backend_name,
            "is_mock_test_container": bool(self.is_mock_test_container),
            "metadata": dict(self.metadata),
        }


class WicJxrBackendProtocol(Protocol):
    """Protocol implemented by both the Windows native WIC COM backend and injectable test backends."""

    @property
    def backend_name(self) -> str: ...

    @property
    def is_mock_test_backend(self) -> bool: ...

    def is_available(self) -> bool: ...

    def probe_capabilities(self) -> WicJxrCapabilityReport: ...

    def encode_to_file(
        self,
        scrgb_rgb: np.ndarray,
        target_path: Path,
        *,
        preferred_precision: str = "HALF",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> WicPixelFormatSpec: ...

    def decode_from_file(
        self,
        source_path: Path,
    ) -> Tuple[np.ndarray, WicPixelFormatSpec, Dict[str, Any]]: ...


# ==============================================================================
# 1. Native Windows WIC COM VTable Implementation (`windowscodecs.dll`)
# ==============================================================================

COINIT_MULTITHREADED: int = 0x0
COINIT_APARTMENTTHREADED: int = 0x2
RPC_E_CHANGED_MODE: int = -2147417850  # 0x80010106
CLSCTX_INPROC_SERVER: int = 0x1
GENERIC_READ: int = 0x80000000
GENERIC_WRITE: int = 0x40000000
WICDecodeMetadataCacheOnDemand: int = 0x0
WICBitmapEncoderNoCache: int = 0x2

_CACHED_WIN32_WIC_CAPABILITY_REPORT: Optional[WicJxrCapabilityReport] = None
_CAPABILITY_PROBE_LOCK = threading.RLock()


def _com_vtable_func(
    interface_ptr: ctypes.c_void_p,
    method_index: int,
    restype: Any,
    *argtypes: Any,
) -> Any:
    """Binds a COM interface method by vtable index using `WINFUNCTYPE` (`__stdcall`)."""
    if not interface_ptr or not interface_ptr.value:
        raise JxrCodecError("Attempted to call COM method on a NULL interface pointer.")
    vtbl_ptr = ctypes.cast(interface_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    func_addr = vtbl_ptr[method_index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(func_addr)


def _com_release(ptr: Optional[ctypes.c_void_p]) -> None:
    """Safely calls `IUnknown::Release` (vtable index 2) on a non-null COM pointer."""
    if ptr is not None and getattr(ptr, "value", None):
        try:
            rel = _com_vtable_func(ptr, 2, ctypes.c_ulong)
            rel(ptr)
        except Exception:
            pass
        finally:
            ptr.value = None


class Win32NativeWicJxrBackend:
    """
    Production Windows WIC (`IWICImagingFactory` / `GUID_ContainerFormatWmp`) JPEG XR encoder
    and decoder using native `ole32.dll` COM vtables.
    Never uses mock containers; validates full floating-point HDR encode + decode capability.
    """

    @property
    def backend_name(self) -> str:
        return "win32_native_wic_wmp"

    @property
    def is_mock_test_backend(self) -> bool:
        return False

    def probe_capabilities(self, *, force_reprobe: bool = False) -> WicJxrCapabilityReport:
        """
        Validates genuine Windows WIC floating-point JPEG XR support by executing a real
        4x4 HDR float (`> 1.0` scRGB) encode + decode round-trip probe:
          1. Verifies `IWICImagingFactory` instantiation.
          2. Verifies `GUID_ContainerFormatWmp` encoder creation.
          3. Verifies `SetPixelFormat` accepts a floating-point HDR format without 8-bit downgrade.
          4. Verifies `CreateDecoderFromFilename` + `CopyPixels` reads back floating-point HDR
             values `> 1.0` within tolerance.
        """
        global _CACHED_WIN32_WIC_CAPABILITY_REPORT
        with _CAPABILITY_PROBE_LOCK:
            if _CACHED_WIN32_WIC_CAPABILITY_REPORT is not None and not force_reprobe:
                return _CACHED_WIN32_WIC_CAPABILITY_REPORT

            if sys.platform != "win32":
                rep = WicJxrCapabilityReport(
                    available=False,
                    platform=sys.platform,
                    is_mock_test_backend=False,
                    reason=(
                        f"Native Windows WIC JPEG XR codec requires Windows (win32); "
                        f"current platform is {sys.platform!r}."
                    ),
                )
                _CACHED_WIN32_WIC_CAPABILITY_REPORT = rep
                return rep

            try:
                probe_arr = np.full((4, 4, 3), 0.5, dtype=np.float16)
                probe_arr[0, 0] = np.array([1.0, 2.0, 4.5], dtype=np.float16)
                probe_arr[2, 2] = np.array([6.0, 8.5, 12.5], dtype=np.float16)

                with tempfile.TemporaryDirectory() as td:
                    probe_file = Path(td) / "wic_hdr_probe.jxr"
                    enc_spec = self.encode_to_file(
                        probe_arr, probe_file, preferred_precision="HALF"
                    )
                    if not probe_file.is_file() or probe_file.stat().st_size <= 0:
                        raise JxrCodecError("WIC probe file was empty after encode.")
                    dec_rgb, dec_spec, _meta = self.decode_from_file(probe_file)
                    peak_val = float(np.max(dec_rgb))
                    max_err = float(np.max(np.abs(dec_rgb - probe_arr.astype(np.float32))))
                    if peak_val <= 1.05:
                        raise JxrFormatNegotiationError(
                            f"WIC probe lost HDR headroom > 1.0 (decoded peak={peak_val:.4f})."
                        )
                    if max_err > 0.15:
                        raise JxrCodecError(
                            f"WIC probe round-trip error too high (max_abs_error={max_err:.4f})."
                        )

                rep = WicJxrCapabilityReport(
                    available=True,
                    platform=sys.platform,
                    is_mock_test_backend=False,
                    encoder_container_guid=GUID_ContainerFormatWmp.to_canonical_string(),
                    negotiated_encode_guid=enc_spec.guid_str,
                    negotiated_encode_format_name=enc_spec.name,
                    decoded_pixel_format_guid=dec_spec.guid_str,
                    decoded_pixel_format_name=dec_spec.name,
                    roundtrip_peak_scrgb=round(peak_val, 4),
                    roundtrip_max_abs_error=round(max_err, 6),
                    reason="Verified genuine Windows WIC floating-point JPEG XR encode+decode round-trip.",
                )
            except Exception as exc:
                rep = WicJxrCapabilityReport(
                    available=False,
                    platform=sys.platform,
                    is_mock_test_backend=False,
                    reason=f"Windows WIC floating-point JPEG XR probe failed: {type(exc).__name__}: {exc}",
                )

            _CACHED_WIN32_WIC_CAPABILITY_REPORT = rep
            return rep

    def is_available(self) -> bool:
        return bool(self.probe_capabilities().available)

    @staticmethod
    def _get_typed_ole32() -> Any:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(JxrGUID),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(JxrGUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        return ole32

    def _create_factory(self, ole32: Any) -> ctypes.c_void_p:
        factory = ctypes.c_void_p(None)
        last_hr = -1
        for clsid in (CLSID_WICImagingFactory2, CLSID_WICImagingFactory):
            last_hr = ole32.CoCreateInstance(
                ctypes.byref(clsid),
                None,
                CLSCTX_INPROC_SERVER,
                ctypes.byref(IID_IWICImagingFactory),
                ctypes.byref(factory),
            )
            if last_hr == 0 and factory.value:
                return factory
        raise JxrCodecUnavailableError(
            f"Failed to instantiate WIC Imaging Factory (HRESULT=0x{last_hr & 0xFFFFFFFF:08X})."
        )

    def encode_to_file(
        self,
        scrgb_rgb: np.ndarray,
        target_path: Path,
        *,
        preferred_precision: str = "HALF",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> WicPixelFormatSpec:
        if sys.platform != "win32":
            raise JxrCodecUnavailableError(JXR_UNAVAILABLE_ACTIONABLE_MESSAGE)

        h, w = int(scrgb_rgb.shape[0]), int(scrgb_rgb.shape[1])
        prec = str(preferred_precision or "HALF").strip().upper()
        if prec == "FLOAT":
            candidate_guids = (
                GUID_WICPixelFormat128bppRGBAFloat,
                GUID_WICPixelFormat96bppRGBFloat,
                GUID_WICPixelFormat64bppRGBAHalf,
                GUID_WICPixelFormat64bppRGBHalf,
                GUID_WICPixelFormat48bppRGBHalf,
            )
        else:
            candidate_guids = (
                GUID_WICPixelFormat64bppRGBAHalf,
                GUID_WICPixelFormat64bppRGBHalf,
                GUID_WICPixelFormat48bppRGBHalf,
                GUID_WICPixelFormat128bppRGBAFloat,
                GUID_WICPixelFormat96bppRGBFloat,
            )

        ole32 = self._get_typed_ole32()
        hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        should_uninit = hr_init in (0, 1)
        if hr_init not in (0, 1, RPC_E_CHANGED_MODE):
            raise JxrCodecUnavailableError(
                f"CoInitializeEx failed before WIC JXR encode (HRESULT=0x{hr_init & 0xFFFFFFFF:08X})."
            )

        factory = ctypes.c_void_p(None)
        stream = ctypes.c_void_p(None)
        encoder = ctypes.c_void_p(None)
        frame_encode = ctypes.c_void_p(None)
        prop_bag = ctypes.c_void_p(None)

        try:
            factory = self._create_factory(ole32)

            create_stream = _com_vtable_func(
                factory, 14, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)
            )
            hr = create_stream(factory, ctypes.byref(stream))
            if hr != 0 or not stream.value:
                raise JxrCodecError(f"IWICImagingFactory::CreateStream failed (0x{hr & 0xFFFFFFFF:08X}).")

            init_from_file = _com_vtable_func(
                stream, 15, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_uint32
            )
            hr = init_from_file(stream, str(target_path), GENERIC_WRITE)
            if hr != 0:
                raise JxrCodecError(
                    f"IWICStream::InitializeFromFilename failed for '{target_path}' (0x{hr & 0xFFFFFFFF:08X})."
                )

            create_encoder = _com_vtable_func(
                factory,
                8,
                ctypes.c_long,
                ctypes.POINTER(JxrGUID),
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = create_encoder(
                factory,
                ctypes.byref(GUID_ContainerFormatWmp),
                None,
                ctypes.byref(encoder),
            )
            if hr != 0 or not encoder.value:
                raise JxrCodecUnavailableError(
                    f"WIC JPEG XR encoder (GUID_ContainerFormatWmp) is unavailable (0x{hr & 0xFFFFFFFF:08X})."
                )

            enc_init = _com_vtable_func(
                encoder, 3, ctypes.c_long, ctypes.c_void_p, ctypes.c_uint32
            )
            hr = enc_init(encoder, stream, WICBitmapEncoderNoCache)
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapEncoder::Initialize failed (0x{hr & 0xFFFFFFFF:08X}).")

            create_frame = _com_vtable_func(
                encoder,
                10,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = create_frame(encoder, ctypes.byref(frame_encode), ctypes.byref(prop_bag))
            if hr != 0 or not frame_encode.value:
                raise JxrCodecError(f"IWICBitmapEncoder::CreateNewFrame failed (0x{hr & 0xFFFFFFFF:08X}).")

            frame_init = _com_vtable_func(
                frame_encode, 3, ctypes.c_long, ctypes.c_void_p
            )
            hr = frame_init(frame_encode, prop_bag)
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapFrameEncode::Initialize failed (0x{hr & 0xFFFFFFFF:08X}).")

            set_size = _com_vtable_func(
                frame_encode, 4, ctypes.c_long, ctypes.c_uint32, ctypes.c_uint32
            )
            hr = set_size(frame_encode, ctypes.c_uint32(w), ctypes.c_uint32(h))
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapFrameEncode::SetSize({w}, {h}) failed (0x{hr & 0xFFFFFFFF:08X}).")

            set_pixel_format = _com_vtable_func(
                frame_encode, 6, ctypes.c_long, ctypes.POINTER(JxrGUID)
            )
            negotiated_spec: Optional[WicPixelFormatSpec] = None
            last_neg_err: Optional[Exception] = None
            for req_guid_str in candidate_guids:
                guid_buf = JxrGUID.from_hex_string(req_guid_str)
                hr = set_pixel_format(frame_encode, ctypes.byref(guid_buf))
                if hr != 0:
                    continue
                actual_str = guid_buf.to_canonical_string()
                try:
                    negotiated_spec = validate_negotiated_wic_pixel_format(req_guid_str, actual_str)
                    break
                except JxrFormatNegotiationError as neg_exc:
                    last_neg_err = neg_exc

            if negotiated_spec is None:
                if last_neg_err is not None:
                    raise last_neg_err
                raise JxrFormatNegotiationError(
                    "WIC JPEG XR encoder failed to negotiate any floating-point HDR pixel format."
                )

            raw_bytes, stride = pack_scrgb_for_wic_format(scrgb_rgb, negotiated_spec)
            c_buf = (ctypes.c_uint8 * len(raw_bytes)).from_buffer_copy(raw_bytes)

            write_pixels = _com_vtable_func(
                frame_encode,
                10,
                ctypes.c_long,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
            )
            hr = write_pixels(
                frame_encode,
                ctypes.c_uint32(h),
                ctypes.c_uint32(stride),
                ctypes.c_uint32(len(raw_bytes)),
                ctypes.cast(c_buf, ctypes.c_void_p),
            )
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapFrameEncode::WritePixels failed (0x{hr & 0xFFFFFFFF:08X}).")

            frame_commit = _com_vtable_func(frame_encode, 12, ctypes.c_long)
            hr = frame_commit(frame_encode)
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapFrameEncode::Commit failed (0x{hr & 0xFFFFFFFF:08X}).")

            enc_commit = _com_vtable_func(encoder, 11, ctypes.c_long)
            hr = enc_commit(encoder)
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapEncoder::Commit failed (0x{hr & 0xFFFFFFFF:08X}).")

            return negotiated_spec
        finally:
            _com_release(prop_bag)
            _com_release(frame_encode)
            _com_release(encoder)
            _com_release(stream)
            _com_release(factory)
            if should_uninit:
                ole32.CoUninitialize()

    def decode_from_file(
        self,
        source_path: Path,
    ) -> Tuple[np.ndarray, WicPixelFormatSpec, Dict[str, Any]]:
        if sys.platform != "win32":
            raise JxrCodecUnavailableError(JXR_UNAVAILABLE_ACTIONABLE_MESSAGE)

        ole32 = self._get_typed_ole32()
        hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        should_uninit = hr_init in (0, 1)
        if hr_init not in (0, 1, RPC_E_CHANGED_MODE):
            raise JxrCodecUnavailableError(
                f"CoInitializeEx failed before WIC JXR decode (0x{hr_init & 0xFFFFFFFF:08X})."
            )

        factory = ctypes.c_void_p(None)
        decoder = ctypes.c_void_p(None)
        frame_decode = ctypes.c_void_p(None)

        try:
            factory = self._create_factory(ole32)

            create_decoder = _com_vtable_func(
                factory,
                3,
                ctypes.c_long,
                ctypes.c_wchar_p,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = create_decoder(
                factory,
                str(source_path),
                None,
                GENERIC_READ,
                WICDecodeMetadataCacheOnDemand,
                ctypes.byref(decoder),
            )
            if hr != 0 or not decoder.value:
                raise JxrCodecError(
                    f"IWICImagingFactory::CreateDecoderFromFilename failed for '{source_path}' (0x{hr & 0xFFFFFFFF:08X})."
                )

            get_frame = _com_vtable_func(
                decoder, 13, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
            )
            hr = get_frame(decoder, ctypes.c_uint32(0), ctypes.byref(frame_decode))
            if hr != 0 or not frame_decode.value:
                raise JxrCodecError(f"IWICBitmapDecoder::GetFrame(0) failed (0x{hr & 0xFFFFFFFF:08X}).")

            get_size = _com_vtable_func(
                frame_decode,
                3,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
            )
            w_u32 = ctypes.c_uint32(0)
            h_u32 = ctypes.c_uint32(0)
            hr = get_size(frame_decode, ctypes.byref(w_u32), ctypes.byref(h_u32))
            if hr != 0 or w_u32.value <= 0 or h_u32.value <= 0:
                raise JxrCodecError(f"IWICBitmapSource::GetSize failed (0x{hr & 0xFFFFFFFF:08X}).")

            get_pf = _com_vtable_func(
                frame_decode, 4, ctypes.c_long, ctypes.POINTER(JxrGUID)
            )
            pf_guid = JxrGUID()
            hr = get_pf(frame_decode, ctypes.byref(pf_guid))
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapSource::GetPixelFormat failed (0x{hr & 0xFFFFFFFF:08X}).")

            pf_str = pf_guid.to_canonical_string()
            spec = validate_negotiated_wic_pixel_format(pf_str, pf_str)

            w = int(w_u32.value)
            h = int(h_u32.value)
            stride = w * spec.bytes_per_pixel
            buf_size = h * stride
            out_buf = (ctypes.c_uint8 * buf_size)()

            copy_pixels = _com_vtable_func(
                frame_decode,
                7,
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
            )
            hr = copy_pixels(
                frame_decode,
                None,
                ctypes.c_uint32(stride),
                ctypes.c_uint32(buf_size),
                ctypes.cast(out_buf, ctypes.c_void_p),
            )
            if hr != 0:
                raise JxrCodecError(f"IWICBitmapSource::CopyPixels failed (0x{hr & 0xFFFFFFFF:08X}).")

            rgb = unpack_scrgb_from_wic_format(bytes(out_buf), w, h, spec)
            return rgb, spec, {"container": "GUID_ContainerFormatWmp"}
        finally:
            _com_release(frame_decode)
            _com_release(decoder)
            _com_release(factory)
            if should_uninit:
                ole32.CoUninitialize()


# ==============================================================================
# 2. Strictly Test-Only Mock Protocol Backend (NEVER Selected in Production)
# ==============================================================================

JXR_MOCK_TEST_MAGIC: bytes = b"PWMOCKJXR_T1"
JXR_WMP_FILE_MAGIC: bytes = JXR_MOCK_TEST_MAGIC  # Retained for import compatibility in tests


class ReferenceFloatJxrContainerBackend:
    """
    STRICTLY TEST-ONLY mock protocol backend (`is_mock_test_backend = True`).
    NEVER selected by `get_active_jxr_backend()` in production on any OS, NEVER advertised
    as genuine JXR capability by `is_jxr_codec_available()`, and NEVER allowed to write a
    production `.jxr` file unless `allow_mock_test_backend=True` is explicitly passed in a
    mock protocol unit test.
    """

    def __init__(
        self,
        *,
        simulate_unavailable: bool = False,
        simulate_negotiated_guid: Optional[str] = None,
        simulate_corrupt_bytes: bool = False,
    ) -> None:
        self.simulate_unavailable: bool = bool(simulate_unavailable)
        self.simulate_negotiated_guid: Optional[str] = simulate_negotiated_guid
        self.simulate_corrupt_bytes: bool = bool(simulate_corrupt_bytes)

    @property
    def backend_name(self) -> str:
        return "mock_test_only_wic_protocol_backend"

    @property
    def is_mock_test_backend(self) -> bool:
        return True

    def is_available(self) -> bool:
        return not self.simulate_unavailable

    def probe_capabilities(self) -> WicJxrCapabilityReport:
        return WicJxrCapabilityReport(
            available=not self.simulate_unavailable,
            platform=sys.platform,
            is_mock_test_backend=True,
            encoder_container_guid="mock_test_only",
            negotiated_encode_guid=self.simulate_negotiated_guid or GUID_WICPixelFormat64bppRGBAHalf,
            negotiated_encode_format_name="MockTestOnly64bppRGBAHalf",
            decoded_pixel_format_guid=self.simulate_negotiated_guid or GUID_WICPixelFormat64bppRGBAHalf,
            decoded_pixel_format_name="MockTestOnly64bppRGBAHalf",
            roundtrip_peak_scrgb=12.5 if not self.simulate_unavailable else 0.0,
            roundtrip_max_abs_error=0.0,
            reason="Mock protocol test backend (test-only, not a genuine JPEG XR bitstream).",
        )

    def encode_to_file(
        self,
        scrgb_rgb: np.ndarray,
        target_path: Path,
        *,
        preferred_precision: str = "HALF",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> WicPixelFormatSpec:
        if self.simulate_unavailable:
            raise JxrCodecUnavailableError(
                "Simulated WIC JPEG XR codec unavailable on this system."
            )

        prec = str(preferred_precision or "HALF").strip().upper()
        req_guid = (
            GUID_WICPixelFormat128bppRGBAFloat
            if prec == "FLOAT"
            else GUID_WICPixelFormat64bppRGBAHalf
        )
        actual_guid = self.simulate_negotiated_guid or req_guid
        spec = validate_negotiated_wic_pixel_format(req_guid, actual_guid)

        h, w = int(scrgb_rgb.shape[0]), int(scrgb_rgb.shape[1])
        raw_scanlines, _stride = pack_scrgb_for_wic_format(scrgb_rgb, spec)
        compressed_scanlines = zlib.compress(raw_scanlines, level=1)

        import json
        meta_dict = dict(metadata or {})
        meta_dict["wic_pixel_format_guid"] = spec.guid_str
        meta_dict["wic_pixel_format_name"] = spec.name
        meta_dict["is_mock_test_container"] = True
        meta_bytes = json.dumps(meta_dict, sort_keys=True).encode("utf-8")

        guid_bytes = spec.guid_str.encode("ascii")
        header = struct.pack(
            "<12sIIHHI",
            JXR_MOCK_TEST_MAGIC,
            w,
            h,
            len(guid_bytes),
            len(meta_bytes),
            len(compressed_scanlines),
        )
        payload = header + guid_bytes + meta_bytes + compressed_scanlines
        if self.simulate_corrupt_bytes:
            payload = payload[:20]
        target_path.write_bytes(payload)
        return spec

    def decode_from_file(
        self,
        source_path: Path,
    ) -> Tuple[np.ndarray, WicPixelFormatSpec, Dict[str, Any]]:
        if self.simulate_unavailable:
            raise JxrCodecUnavailableError(
                "Simulated WIC JPEG XR decoder unavailable on this system."
            )
        if not source_path.is_file():
            raise FileNotFoundError(f"Mock test JXR file not found: '{source_path}'")
        data = source_path.read_bytes()
        header_sz = struct.calcsize("<12sIIHHI")
        if len(data) < header_sz:
            raise JxrCodecError(
                f"Corrupt or truncated mock test file '{source_path}' ({len(data)} bytes)."
            )
        magic, w, h, guid_len, meta_len, comp_len = struct.unpack(
            "<12sIIHHI", data[:header_sz]
        )
        if magic != JXR_MOCK_TEST_MAGIC:
            raise JxrCodecError(
                f"Invalid mock test container header in '{source_path}'."
            )
        pos = header_sz
        if len(data) < pos + guid_len + meta_len + comp_len:
            raise JxrCodecError(
                f"Truncated mock test payload in '{source_path}'."
            )
        guid_str = data[pos : pos + guid_len].decode("ascii")
        pos += guid_len
        import json
        meta_bytes = data[pos : pos + meta_len]
        pos += meta_len
        comp_bytes = data[pos : pos + comp_len]

        spec = validate_negotiated_wic_pixel_format(guid_str, guid_str)
        raw_scanlines = zlib.decompress(comp_bytes)
        rgb = unpack_scrgb_from_wic_format(raw_scanlines, w, h, spec)
        meta = json.loads(meta_bytes.decode("utf-8")) if meta_bytes else {}
        return rgb, spec, meta


MockTestOnlyWicJxrBackend = ReferenceFloatJxrContainerBackend

_ACTIVE_JXR_BACKEND_LOCK = threading.RLock()
_CUSTOM_JXR_BACKEND: Optional[WicJxrBackendProtocol] = None
_JXR_TMP_SEQ: int = 0


def get_active_jxr_backend() -> WicJxrBackendProtocol:
    """
    Returns the active production WIC `.jxr` backend (`Win32NativeWicJxrBackend`), or a custom
    backend only if explicitly injected via `set_active_jxr_backend()`.
    NEVER falls back to `ReferenceFloatJxrContainerBackend` in production on any OS!
    """
    with _ACTIVE_JXR_BACKEND_LOCK:
        if _CUSTOM_JXR_BACKEND is not None:
            return _CUSTOM_JXR_BACKEND
        return Win32NativeWicJxrBackend()


def set_active_jxr_backend(backend: Optional[WicJxrBackendProtocol]) -> None:
    """Overrides (or resets when `None`) the active `.jxr` codec backend for explicit unit testing."""
    global _CUSTOM_JXR_BACKEND
    with _ACTIVE_JXR_BACKEND_LOCK:
        _CUSTOM_JXR_BACKEND = backend


def probe_jxr_codec_capabilities(*, force_reprobe: bool = False) -> WicJxrCapabilityReport:
    """
    Probes and returns the `WicJxrCapabilityReport` for the genuine native Windows WIC
    floating-point JPEG XR codec. Never reports a mock test backend as genuine system capability.
    """
    native = Win32NativeWicJxrBackend()
    return native.probe_capabilities(force_reprobe=force_reprobe)


def is_jxr_codec_available() -> bool:
    """
    Returns True ONLY when a genuine floating-point JPEG XR codec (`Win32NativeWicJxrBackend`
    with verified encode+decode HDR float support, or a non-mock custom backend) is available.
    Always returns False on Linux or when only a mock test backend is present.
    """
    try:
        backend = get_active_jxr_backend()
        if getattr(backend, "is_mock_test_backend", False):
            return False
        return bool(backend.is_available())
    except Exception:
        return False


def read_jxr_file(
    file_path: Path | str,
    *,
    backend: Optional[WicJxrBackendProtocol] = None,
    allow_mock_test_backend: bool = False,
) -> JxrDecodedImage:
    """
    Reads and decodes a floating-point HDR JPEG XR (`.jxr`) file from disk and computes
    radiometric verification metrics.
    """
    p = Path(file_path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"JPEG XR file does not exist: '{p}'")
    raw_file_bytes = p.read_bytes()
    if len(raw_file_bytes) <= 0:
        raise JxrCodecError(f"JPEG XR file '{p}' is empty (0 bytes).")

    sha = hashlib.sha256(raw_file_bytes).hexdigest()
    eff_backend = backend or get_active_jxr_backend()
    is_mock = bool(getattr(eff_backend, "is_mock_test_backend", False))
    if is_mock and not allow_mock_test_backend:
        raise JxrCodecUnavailableError(
            "Refusing to decode using mock test backend without allow_mock_test_backend=True."
        )
    if not is_mock and raw_file_bytes.startswith(JXR_MOCK_TEST_MAGIC):
        raise JxrCodecError(
            f"File '{p}' contains a mock test container header ({JXR_MOCK_TEST_MAGIC!r}), "
            "not a genuine ITU-T T.832 / Windows WIC JPEG XR bitstream."
        )

    rgb_f32, spec, meta = eff_backend.decode_from_file(p)
    if not np.all(np.isfinite(rgb_f32)):
        raise JxrCodecError(f"Decoded JPEG XR file '{p}' contains non-finite NaN/Inf samples.")

    h, w = int(rgb_f32.shape[0]), int(rgb_f32.shape[1])
    min_ch = float(np.min(rgb_f32))
    max_ch = float(np.max(rgb_f32))
    luma = 0.2126 * rgb_f32[..., 0] + 0.7152 * rgb_f32[..., 1] + 0.0722 * rgb_f32[..., 2]
    mean_nits = float(np.mean(np.maximum(luma, 0.0))) * SCRGB_NOMINAL_UNIT_NITS
    peak_nits = max(0.0, max_ch) * SCRGB_NOMINAL_UNIT_NITS

    return JxrDecodedImage(
        file_path=str(p),
        width=w,
        height=h,
        pixel_format_guid=spec.guid_str,
        pixel_format_name=spec.name,
        pixel_precision=spec.dtype_str,
        rgb_pixels=rgb_f32,
        min_channel_value=min_ch,
        max_channel_value=max_ch,
        mean_luminance_nits=mean_nits,
        peak_luminance_nits=peak_nits,
        has_values_above_one=bool(max_ch > 1.0005),
        file_size_bytes=len(raw_file_bytes),
        sha256_hex=sha,
        backend_name=eff_backend.backend_name,
        is_mock_test_container=is_mock,
        metadata=meta,
    )


def verify_jxr_file(
    file_path: Path | str,
    *,
    expected_scrgb: Optional[np.ndarray] = None,
    backend: Optional[WicJxrBackendProtocol] = None,
    allow_mock_test_backend: bool = False,
    max_abs_tolerance: float = 0.025,
) -> JxrDecodedImage:
    """
    Independently decodes and verifies a written `.jxr` file on disk.
    """
    decoded = read_jxr_file(
        file_path,
        backend=backend,
        allow_mock_test_backend=allow_mock_test_backend,
    )
    if expected_scrgb is not None:
        exp_h, exp_w = int(expected_scrgb.shape[0]), int(expected_scrgb.shape[1])
        if (decoded.width, decoded.height) != (exp_w, exp_h):
            raise JxrCodecError(
                f"JPEG XR dimension mismatch: decoded {decoded.width}x{decoded.height}, expected {exp_w}x{exp_h}."
            )
        exp_f32 = np.asarray(expected_scrgb[:, :, :3], dtype=np.float32)
        exp_max = float(np.max(exp_f32))
        if exp_max > 1.05 and not decoded.has_values_above_one:
            raise JxrCodecError(
                f"JPEG XR HDR headroom lost: source peak={exp_max:.4f} (>1.0), "
                f"but decoded .jxr max={decoded.max_channel_value:.4f} (clamped to <=1.0 SDR!)."
            )
        max_diff = float(np.max(np.abs(decoded.rgb_pixels - exp_f32)))
        if max_diff > float(max_abs_tolerance):
            raise JxrCodecError(
                f"JPEG XR pixel/channel verification failed: max abs diff={max_diff:.5f} > {max_abs_tolerance}."
            )
    return decoded


def write_jxr_atomic(
    scrgb_pixels: np.ndarray,
    target_path: Path | str,
    *,
    is_hdr_surface: bool = True,
    pixel_type: str = "HALF",
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    capture_id: str = "",
    extra_metadata: Optional[Dict[str, Any]] = None,
    allow_overwrite: bool = False,
    verify_after_write: bool = True,
    backend: Optional[WicJxrBackendProtocol] = None,
    allow_mock_test_backend: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Tuple[Path, JxrDecodedImage]:
    """
    Atomically encodes `scrgb_pixels` to a floating-point HDR JPEG XR (`.jxr`) file via a
    sibling `.tmp` file, runs `verify_jxr_file` round-trip readback verification, and replaces
    `target_path` only after verification succeeds.

    P0-B Guardrail:
      - In production (`allow_mock_test_backend=False`), refuses to use `ReferenceFloatJxrContainerBackend`
        and raises `JxrCodecUnavailableError` if a genuine Windows WIC floating-point `.jxr` codec
        is unavailable.
    """
    global _JXR_TMP_SEQ
    if cancel_check is not None and cancel_check():
        raise InterruptedError("JPEG XR (.jxr) export was cancelled before start.")

    valid_rgb = validate_genuine_hdr_source(scrgb_pixels, is_hdr_surface=is_hdr_surface)
    prec = str(pixel_type or "HALF").strip().upper()
    target_dt = np.float32 if prec == "FLOAT" else np.float16
    sanitized_rgb, _ = sanitize_scrgb_buffer(
        valid_rgb, preserve_wide_gamut_negatives=True, target_dtype=target_dt
    )

    eff_backend = backend or get_active_jxr_backend()
    is_mock = bool(getattr(eff_backend, "is_mock_test_backend", False))
    if is_mock and not allow_mock_test_backend:
        raise JxrCodecUnavailableError(
            "Refusing to write mock test container in production mode (allow_mock_test_backend=False). "
            + JXR_UNAVAILABLE_ACTIONABLE_MESSAGE
        )
    if not is_mock and not eff_backend.is_available():
        raise JxrCodecUnavailableError(JXR_UNAVAILABLE_ACTIONABLE_MESSAGE)

    dest = Path(target_path).expanduser()
    if dest.suffix.lower() not in (".jxr", ".jxr_mock_test"):
        dest = dest.with_suffix(".jxr_mock_test" if is_mock else ".jxr")
    parent_dir = dest.parent
    parent_dir.mkdir(parents=True, exist_ok=True)

    with _ACTIVE_JXR_BACKEND_LOCK:
        _JXR_TMP_SEQ += 1
        seq = _JXR_TMP_SEQ

    tmp_path = parent_dir / (
        f".{dest.name}.{os.getpid()}.{threading.get_ident()}.{time.perf_counter_ns()}.{seq}.tmp{dest.suffix}"
    )
    claimed_dest: Optional[Path] = None

    try:
        meta: Dict[str, Any] = {
            "color_space": SCRGB_COLOR_SPACE_ID,
            "white_luminance_nits": round(float(white_scale) * SCRGB_NOMINAL_UNIT_NITS, 2),
            "capture_id": str(capture_id),
        }
        if extra_metadata:
            meta.update(extra_metadata)

        eff_backend.encode_to_file(
            sanitized_rgb,
            tmp_path,
            preferred_precision=prec,
            metadata=meta,
        )

        if cancel_check is not None and cancel_check():
            raise InterruptedError("JPEG XR (.jxr) export cancelled after encode.")

        try:
            with open(tmp_path, "r+b") as fh:
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass

        tol = 0.05 if prec == "HALF" else 0.01
        if verify_after_write:
            decoded = verify_jxr_file(
                tmp_path,
                expected_scrgb=sanitized_rgb,
                backend=eff_backend,
                allow_mock_test_backend=allow_mock_test_backend,
                max_abs_tolerance=tol,
            )
        else:
            decoded = read_jxr_file(
                tmp_path,
                backend=eff_backend,
                allow_mock_test_backend=allow_mock_test_backend,
            )

        claimed_id = None
        if allow_overwrite:
            final_dest = dest
        else:
            claimed_id = None
            if not dest.exists():
                try:
                    fd = os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
                    try:
                        _fst = os.fstat(fd)
                        claimed_id = (int(_fst.st_dev), int(_fst.st_ino), int(_fst.st_size))
                    finally:
                        os.close(fd)
                    claimed_dest = dest
                except FileExistsError:
                    pass
            if claimed_dest is None:
                counter = 1
                while True:
                    cand = parent_dir / f"{dest.stem}_{counter}{dest.suffix}"
                    try:
                        fd = os.open(str(cand), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
                        try:
                            _fst = os.fstat(fd)
                            claimed_id = (int(_fst.st_dev), int(_fst.st_ino), int(_fst.st_size))
                        finally:
                            os.close(fd)
                        claimed_dest = cand
                        break
                    except FileExistsError:
                        counter += 1
            final_dest = claimed_dest
            if claimed_id is None or claimed_id[2] != 0 or final_dest.is_symlink():
                raise OSError(
                    f"Refusing to publish '{final_dest.name}': reservation stub ownership lost before replace."
                )
            _st_jpre = os.lstat(final_dest)
            if (int(_st_jpre.st_dev), int(_st_jpre.st_ino), int(_st_jpre.st_size)) != claimed_id:
                raise OSError(
                    f"Refusing to publish '{final_dest.name}': reservation stub changed by another writer."
                )

        os.replace(str(tmp_path), str(final_dest))
        final_decoded = JxrDecodedImage(
            file_path=str(final_dest),
            width=decoded.width,
            height=decoded.height,
            pixel_format_guid=decoded.pixel_format_guid,
            pixel_format_name=decoded.pixel_format_name,
            pixel_precision=decoded.pixel_precision,
            rgb_pixels=decoded.rgb_pixels,
            min_channel_value=decoded.min_channel_value,
            max_channel_value=decoded.max_channel_value,
            mean_luminance_nits=decoded.mean_luminance_nits,
            peak_luminance_nits=decoded.peak_luminance_nits,
            has_values_above_one=decoded.has_values_above_one,
            file_size_bytes=decoded.file_size_bytes,
            sha256_hex=decoded.sha256_hex,
            backend_name=decoded.backend_name,
            is_mock_test_container=decoded.is_mock_test_container,
            metadata=decoded.metadata,
        )
        return final_dest, final_decoded

    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        if claimed_dest is not None:
            try:
                _cid = locals().get("claimed_id")
                if _cid is not None and not claimed_dest.is_symlink():
                    _st_cl = os.lstat(claimed_dest)
                    if (int(_st_cl.st_dev), int(_st_cl.st_ino), int(_st_cl.st_size)) == (_cid[0], _cid[1], 0):
                        claimed_dest.unlink(missing_ok=True)
            except OSError:
                pass
        raise
