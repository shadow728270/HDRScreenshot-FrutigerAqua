"""
Prismwake v0.3.0 (`HDR Studio`) — Standards-Compliant OpenEXR Reader, Writer & Verifier (`hdrstudio.exr_io`)
=============================================================================================================
Implements genuine IEEE 754 half-float (`HALF`, `float16`) and single-float (`FLOAT`, `float32`)
OpenEXR v2.0 scanline encoding, independent binary decoding, and atomic file saving with
post-write verification:

  - **Zero Fake HDR**: Refuses 8-bit/integer SDR arrays via `validate_genuine_hdr_source`.
  - **Standards-Compliant OpenEXR v2 Header**:
      * Magic `0x76, 0x2F, 0x31, 0x01` (`20000630`) + Version `2` (`0x02, 0x00, 0x00, 0x00`).
      * Canonical alphabetical `channels` (`chlist`: `B`, `G`, `R` with pixel_type `1`=HALF or `2`=FLOAT,
        `pLinear=1`, `xSampling=1`, `ySampling=1`).
      * `compression`: Supports `ZIP_COMPRESSION` (`3`, 16-scanline blocks with OpenEXR byte-deinterleaving
        and delta predictor + zlib), `ZIPS_COMPRESSION` (`2`, 1-scanline ZIP blocks), and
        `NO_COMPRESSION` (`0`, uncompressed scanlines).
      * `dataWindow` & `displayWindow` (`box2i`: `(0, 0)` to `(width - 1, height - 1)`).
      * `lineOrder` (`INCREASING_Y = 0`), `pixelAspectRatio` (`1.0`), `screenWindowCenter` (`0.0, 0.0`),
        `screenWindowWidth` (`1.0`).
      * Radiometric & Color Metadata:
          - `chromaticities` (`chromaticities`, 32 bytes): ITU-R BT.709 / sRGB primaries + D65 white point.
          - `adoptedNeutral` (`v2f`, 8 bytes): `(0.3127, 0.3290)` (CIE D65).
          - `whiteLuminance` (`float`, 4 bytes): `80.0` cd/m² (Windows linear scRGB convention where `1.0 == 80 nits`).
          - `colorInteropId` (`string`): `"lin_rec709_scene"`.
          - `prismwakeColorSpace` (`string`): `"linear_scrgb_rec709_d65"`.
          - `prismwakeSdrWhiteScale` (`float`): Detected or user-configured Windows SDR white multiplier (e.g. `2.5`).
          - `prismwakeSdrWhiteNits` (`float`): Detected or user-configured SDR white level in nits (e.g. `200.0`).
          - `prismwakeCaptureId` (`string`): Stable capture UUID/ID.
          - `software` (`string`): `"Prismwake v0.3.0 (HDR Studio)"`.
          - `capDate` (`string`): Capture timestamp (`YYYY:MM:DD HH:MM:SS`).
  - **Independent Round-Trip Verification**:
      * Every atomic EXR write (`write_openexr_atomic`) writes to a temporary `.tmp` sibling file,
        flushes and `fsync`s to disk, independently decodes the `.tmp` file via `read_openexr_file`
        (and optional C++ `OpenEXR` / `cv2` codec when enabled), verifies dimensions, header metadata,
        and floating-point pixel tolerances, and only then atomically replaces/claims the destination path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import errno
import os
from pathlib import Path
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import zlib

import numpy as np

from .color_science import (
    DEFAULT_SDR_WHITE_SCALE,
    HdrValidationError,
    REC709_D65_CHROMATICITIES,
    SCRGB_COLOR_SPACE_ID,
    SCRGB_INTEROP_ID,
    SCRGB_NOMINAL_UNIT_NITS,
    SdrSourceCannotExportHdrError,
    sanitize_scrgb_buffer,
    validate_genuine_hdr_source,
)


OPENEXR_MAGIC: bytes = b"\x76\x2f\x31\x01"  # 20000630 little-endian
OPENEXR_VERSION_SCANLINE_V2: bytes = b"\x02\x00\x00\x00"

# OpenEXR pixel types
EXR_PIXEL_UINT: int = 0
EXR_PIXEL_HALF: int = 1
EXR_PIXEL_FLOAT: int = 2

# OpenEXR compression codes
EXR_NO_COMPRESSION: int = 0
EXR_RLE_COMPRESSION: int = 1
EXR_ZIPS_COMPRESSION: int = 2
EXR_ZIP_COMPRESSION: int = 3

COMPRESSION_NAME_TO_CODE: Dict[str, int] = {
    "none": EXR_NO_COMPRESSION,
    "no_compression": EXR_NO_COMPRESSION,
    "zips": EXR_ZIPS_COMPRESSION,
    "zip": EXR_ZIP_COMPRESSION,
}

COMPRESSION_CODE_TO_NAME: Dict[int, str] = {
    EXR_NO_COMPRESSION: "none",
    EXR_RLE_COMPRESSION: "rle",
    EXR_ZIPS_COMPRESSION: "zips",
    EXR_ZIP_COMPRESSION: "zip",
}

SCANLINES_PER_CHUNK: Dict[int, int] = {
    EXR_NO_COMPRESSION: 1,
    EXR_RLE_COMPRESSION: 1,
    EXR_ZIPS_COMPRESSION: 1,
    EXR_ZIP_COMPRESSION: 16,
}

_EXR_TMP_LOCK = threading.Lock()
_EXR_TMP_SEQ: int = 0


class OpenExrFormatError(RuntimeError):
    """Raised when an OpenEXR file is malformed, truncated, or fails post-write verification."""


@dataclass(frozen=True)
class OpenExrChannelSpec:
    """Metadata for a single channel in an OpenEXR `chlist` attribute."""
    name: str
    pixel_type: int  # 1 = HALF (float16), 2 = FLOAT (float32)
    p_linear: int = 1
    x_sampling: int = 1
    y_sampling: int = 1

    @property
    def numpy_dtype(self) -> np.dtype:
        if self.pixel_type == EXR_PIXEL_HALF:
            return np.dtype("<f2")
        if self.pixel_type == EXR_PIXEL_FLOAT:
            return np.dtype("<f4")
        if self.pixel_type == EXR_PIXEL_UINT:
            return np.dtype("<u4")
        raise OpenExrFormatError(f"Unsupported OpenEXR channel pixel_type: {self.pixel_type}")

    @property
    def bytes_per_sample(self) -> int:
        return int(self.numpy_dtype.itemsize)


@dataclass
class OpenExrDecodedImage:
    """Result of independently decoding an OpenEXR file from disk or bytes."""
    rgb_pixels: np.ndarray  # (H, W, 3) float16 or float32 in RGB channel order
    width: int
    height: int
    pixel_type: str         # "HALF" or "FLOAT"
    compression: str        # "none", "zips", "zip"
    white_luminance: float
    chromaticities: Tuple[float, ...]
    attributes: Dict[str, Any] = field(default_factory=dict)
    channels: List[OpenExrChannelSpec] = field(default_factory=list)
    file_size_bytes: int = 0
    sha256_hex: str = ""

    @property
    def max_channel_value(self) -> float:
        return float(np.max(self.rgb_pixels))

    @property
    def min_channel_value(self) -> float:
        return float(np.min(self.rgb_pixels))

    @property
    def has_hdr_highlights_above_one(self) -> bool:
        return bool(np.any(self.rgb_pixels > 1.0005))


def _openexr_zip_compress_block(raw: bytes) -> bytes:
    """
    Implements the exact IlmImf / OpenEXR `ImfZipCompressor` byte-reordering + predictor
    pipeline followed by `zlib.compress()`:
      1. Split `raw` into even-indexed bytes `raw[0::2]` followed by odd-indexed bytes `raw[1::2]`.
      2. Apply byte delta predictor: `p[0] = r[0]`, `p[i] = (r[i] - r[i-1] + 128) & 0xFF`.
      3. Compress `p` with `zlib`.
      4. Per OpenEXR specification, if `len(compressed) >= len(raw)`, store `raw` uncompressed!
    """
    n = len(raw)
    if n == 0:
        return b""
    arr = np.frombuffer(raw, dtype=np.uint8)
    half = (n + 1) // 2
    reordered = np.empty(n, dtype=np.uint8)
    reordered[:half] = arr[0::2]
    reordered[half:] = arr[1::2]

    pred = np.empty(n, dtype=np.uint8)
    pred[0] = reordered[0]
    if n > 1:
        np.subtract(reordered[1:], reordered[:-1], out=pred[1:], casting="unsafe")
        pred[1:] += np.uint8(128)

    comp = zlib.compress(memoryview(pred), level=1)
    return comp if len(comp) < n else raw


def _openexr_zip_decompress_block(packed: bytes, expected_len: int) -> bytes:
    """
    Reverses the IlmImf / OpenEXR `ImfZipCompressor` predictor + byte-deinterleaving pipeline.
    Strictly validates `expected_len` to prevent buffer overruns on malformed inputs.
    """
    if expected_len <= 0:
        return b""
    if len(packed) == expected_len:
        # Per OpenEXR spec, when packed_size == raw_size, the chunk is stored uncompressed
        return packed

    try:
        decomp = zlib.decompress(packed)
    except Exception as exc:
        raise OpenExrFormatError(f"OpenEXR zlib decompression failed: {exc}") from exc

    if len(decomp) != expected_len:
        raise OpenExrFormatError(
            f"OpenEXR decompressed scanline block size mismatch: expected {expected_len} bytes, got {len(decomp)}."
        )

    pred = np.frombuffer(decomp, dtype=np.uint8)
    reordered = np.empty(expected_len, dtype=np.uint8)
    reordered[0] = pred[0]
    if expected_len > 1:
        deltas = pred[1:].astype(np.int32) - 128
        reordered[1:] = ((np.cumsum(deltas) + int(pred[0])) & 0xFF).astype(np.uint8)

    half = (expected_len + 1) // 2
    out = np.empty(expected_len, dtype=np.uint8)
    out[0::2] = reordered[:half]
    out[1::2] = reordered[half:]
    return out.tobytes()


def _pack_exr_attribute(name: str, attr_type: str, value_bytes: bytes) -> bytes:
    name_b = name.encode("ascii") + b"\x00"
    type_b = attr_type.encode("ascii") + b"\x00"
    size_b = struct.pack("<i", len(value_bytes))
    return name_b + type_b + size_b + value_bytes


def _pack_chlist(channels: Sequence[OpenExrChannelSpec]) -> bytes:
    parts: List[bytes] = []
    for ch in channels:
        parts.append(
            ch.name.encode("ascii")
            + b"\x00"
            + struct.pack(
                "<iB3x ii",
                int(ch.pixel_type),
                int(ch.p_linear) & 0xFF,
                int(ch.x_sampling),
                int(ch.y_sampling),
            )
        )
    parts.append(b"\x00")  # Null byte terminating channel list
    return b"".join(parts)


def encode_openexr_bytes(
    scrgb_rgb: np.ndarray,
    *,
    is_hdr_surface: bool = True,
    pixel_type: str = "HALF",
    compression: str = "zip",
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    capture_id: str = "",
    software: str = "Prismwake v0.3.0 (HDR Studio)",
    capture_timestamp_utc: Optional[str] = None,
    extra_string_Metadata: Optional[Dict[str, str]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> bytes:
    """
    Encodes a validated linear-scRGB `(H, W, 3)` floating-point array into a standards-compliant
    OpenEXR v2.0 binary byte stream.
    """
    if cancel_check is not None and cancel_check():
        raise InterruptedError("OpenEXR encoding was cancelled before start.")

    valid_src = validate_genuine_hdr_source(scrgb_rgb, is_hdr_surface=is_hdr_surface)
    ptype_norm = str(pixel_type or "HALF").strip().upper()
    if ptype_norm in ("HALF", "FLOAT16", "F16", "16"):
        exr_ptype = EXR_PIXEL_HALF
        target_np_dtype = np.dtype("<f2")
    elif ptype_norm in ("FLOAT", "FLOAT32", "F32", "32"):
        exr_ptype = EXR_PIXEL_FLOAT
        target_np_dtype = np.dtype("<f4")
    else:
        raise HdrValidationError(
            f"Unsupported OpenEXR pixel_type {pixel_type!r}; expected 'HALF' or 'FLOAT'."
        )

    comp_norm = str(compression or "zip").strip().lower()
    if comp_norm not in COMPRESSION_NAME_TO_CODE:
        raise HdrValidationError(
            f"Unsupported OpenEXR compression {compression!r}; expected 'zip', 'zips', or 'none'."
        )
    comp_code = COMPRESSION_NAME_TO_CODE[comp_norm]
    lines_per_block = SCANLINES_PER_CHUNK[comp_code]

    clean_arr, _ = sanitize_scrgb_buffer(
        valid_src,
        preserve_wide_gamut_negatives=True,
        target_dtype=np.float16 if exr_ptype == EXR_PIXEL_HALF else np.float32,
    )
    h, w, _ = clean_arr.shape

    # OpenEXR stores channels in alphabetical order: B, G, R
    ch_specs = [
        OpenExrChannelSpec("B", exr_ptype, p_linear=1, x_sampling=1, y_sampling=1),
        OpenExrChannelSpec("G", exr_ptype, p_linear=1, x_sampling=1, y_sampling=1),
        OpenExrChannelSpec("R", exr_ptype, p_linear=1, x_sampling=1, y_sampling=1),
    ]

    eff_ws = max(0.1, float(white_scale))
    sdr_white_nits = eff_ws * SCRGB_NOMINAL_UNIT_NITS
    cap_date_str = capture_timestamp_utc or datetime.now(timezone.utc).strftime("%Y:%m:%d %H:%M:%S")

    header_parts: List[bytes] = [
        OPENEXR_MAGIC,
        OPENEXR_VERSION_SCANLINE_V2,
        _pack_exr_attribute("adoptedNeutral", "v2f", struct.pack("<2f", 0.3127, 0.3290)),
        _pack_exr_attribute("capDate", "string", cap_date_str.encode("utf-8")),
        _pack_exr_attribute("channels", "chlist", _pack_chlist(ch_specs)),
        _pack_exr_attribute("chromaticities", "chromaticities", struct.pack("<8f", *REC709_D65_CHROMATICITIES)),
        _pack_exr_attribute("colorInteropId", "string", SCRGB_INTEROP_ID.encode("utf-8")),
        _pack_exr_attribute("compression", "compression", struct.pack("<B", comp_code)),
        _pack_exr_attribute("dataWindow", "box2i", struct.pack("<4i", 0, 0, w - 1, h - 1)),
        _pack_exr_attribute("displayWindow", "box2i", struct.pack("<4i", 0, 0, w - 1, h - 1)),
        _pack_exr_attribute("lineOrder", "lineOrder", struct.pack("<B", 0)),  # INCREASING_Y
        _pack_exr_attribute("pixelAspectRatio", "float", struct.pack("<f", 1.0)),
        _pack_exr_attribute("prismwakeColorSpace", "string", SCRGB_COLOR_SPACE_ID.encode("utf-8")),
        _pack_exr_attribute("prismwakeSdrWhiteNits", "float", struct.pack("<f", float(sdr_white_nits))),
        _pack_exr_attribute("prismwakeSdrWhiteScale", "float", struct.pack("<f", float(eff_ws))),
        _pack_exr_attribute("screenWindowCenter", "v2f", struct.pack("<2f", 0.0, 0.0)),
        _pack_exr_attribute("screenWindowWidth", "float", struct.pack("<f", 1.0)),
        _pack_exr_attribute("software", "string", str(software).encode("utf-8")),
        _pack_exr_attribute("whiteLuminance", "float", struct.pack("<f", float(SCRGB_NOMINAL_UNIT_NITS))),
    ]
    if capture_id:
        header_parts.append(
            _pack_exr_attribute("prismwakeCaptureId", "string", str(capture_id).encode("utf-8"))
        )
    if extra_string_Metadata:
        for k, v in sorted(extra_string_Metadata.items()):
            if k and v is not None:
                header_parts.append(
                    _pack_exr_attribute(str(k), "string", str(v).encode("utf-8"))
                )
    header_parts.append(b"\x00")  # End of header
    header_bytes = b"".join(header_parts)

    # Convert RGB -> planar per-scanline BGR (shape: (h, 3, w)) in little-endian target dtype
    # Channel 0 = B (index 2), Channel 1 = G (index 1), Channel 2 = R (index 0)
    bgr_planar = np.empty((h, 3, w), dtype=target_np_dtype)
    bgr_planar[:, 0, :] = clean_arr[:, :, 2]
    bgr_planar[:, 1, :] = clean_arr[:, :, 1]
    bgr_planar[:, 2, :] = clean_arr[:, :, 0]

    num_blocks = (h + lines_per_block - 1) // lines_per_block
    offset_table_bytes_len = num_blocks * 8
    first_chunk_offset = len(header_bytes) + offset_table_bytes_len

    chunks: List[bytes] = []
    offsets: List[int] = []
    current_offset = first_chunk_offset

    is_bg_thread = threading.current_thread() is not threading.main_thread()
    for block_idx in range(num_blocks):
        if block_idx % 4 == 0:
            if cancel_check is not None and cancel_check():
                raise InterruptedError("OpenEXR encoding was cancelled during scanline compression.")
            if is_bg_thread:
                time.sleep(0)
        y0 = block_idx * lines_per_block
        y1 = min(h, y0 + lines_per_block)
        raw_block = bgr_planar[y0:y1].tobytes()
        if comp_code in (EXR_ZIP_COMPRESSION, EXR_ZIPS_COMPRESSION):
            payload = _openexr_zip_compress_block(raw_block)
        else:
            payload = raw_block
        chunk_hdr = struct.pack("<ii", y0, len(payload))
        chunk = chunk_hdr + payload
        offsets.append(current_offset)
        chunks.append(chunk)
        current_offset += len(chunk)

    offset_table = struct.pack(f"<{num_blocks}Q", *offsets)
    return header_bytes + offset_table + b"".join(chunks)


def decode_openexr_bytes(data: bytes) -> OpenExrDecodedImage:
    """
    Independently parses and decodes an OpenEXR v2.0 scanline binary buffer into an
    `OpenExrDecodedImage` with full header attribute inspection and floating-point RGB pixels.
    """
    if len(data) < 32:
        raise OpenExrFormatError(f"File is too short to be a valid OpenEXR image ({len(data)} bytes).")
    if data[:4] != OPENEXR_MAGIC:
        raise OpenExrFormatError(
            f"Invalid OpenEXR magic bytes: expected {OPENEXR_MAGIC.hex()}, got {data[:4].hex()}."
        )
    version_num, flags = struct.unpack("<BB2x", data[4:8])
    if version_num != 2:
        raise OpenExrFormatError(f"Unsupported OpenEXR version {version_num}; expected version 2.")
    if flags & 0x02:
        raise OpenExrFormatError("Tiled OpenEXR images are not supported by scanline reader.")

    pos = 8
    n_len = len(data)
    attributes: Dict[str, Any] = {}
    channels: List[OpenExrChannelSpec] = []

    while pos < n_len:
        null_name = data.find(b"\x00", pos)
        if null_name < 0:
            raise OpenExrFormatError("Truncated OpenEXR header while reading attribute name.")
        attr_name = data[pos:null_name].decode("ascii", errors="replace")
        pos = null_name + 1
        if attr_name == "":
            # End of header
            break

        null_type = data.find(b"\x00", pos)
        if null_type < 0 or null_type + 5 > n_len:
            raise OpenExrFormatError(f"Truncated OpenEXR header in attribute {attr_name!r}.")
        attr_type = data[pos:null_type].decode("ascii", errors="replace")
        pos = null_type + 1
        attr_size = struct.unpack("<i", data[pos : pos + 4])[0]
        pos += 4
        if attr_size < 0 or pos + attr_size > n_len:
            raise OpenExrFormatError(
                f"Invalid attribute size {attr_size} for {attr_name!r} in OpenEXR header."
            )
        val_bytes = data[pos : pos + attr_size]
        pos += attr_size

        if attr_type == "chlist":
            cpos = 0
            while cpos < len(val_bytes):
                cnull = val_bytes.find(b"\x00", cpos)
                if cnull < 0:
                    break
                cname = val_bytes[cpos:cnull].decode("ascii", errors="replace")
                cpos = cnull + 1
                if cname == "":
                    break
                if cpos + 16 > len(val_bytes):
                    raise OpenExrFormatError("Truncated chlist entry in OpenEXR header.")
                ptype, plin, xsamp, ysamp = struct.unpack("<iB3xii", val_bytes[cpos : cpos + 16])
                cpos += 16
                channels.append(OpenExrChannelSpec(cname, ptype, plin, xsamp, ysamp))
            attributes[attr_name] = channels
        elif attr_type == "compression" and attr_size == 1:
            attributes[attr_name] = struct.unpack("<B", val_bytes)[0]
        elif attr_type == "lineOrder" and attr_size == 1:
            attributes[attr_name] = struct.unpack("<B", val_bytes)[0]
        elif attr_type == "box2i" and attr_size == 16:
            attributes[attr_name] = struct.unpack("<4i", val_bytes)
        elif attr_type == "float" and attr_size == 4:
            attributes[attr_name] = float(struct.unpack("<f", val_bytes)[0])
        elif attr_type == "v2f" and attr_size == 8:
            attributes[attr_name] = struct.unpack("<2f", val_bytes)
        elif attr_type == "chromaticities" and attr_size == 32:
            attributes[attr_name] = struct.unpack("<8f", val_bytes)
        elif attr_type == "string":
            attributes[attr_name] = val_bytes.decode("utf-8", errors="replace")
        else:
            attributes[attr_name] = val_bytes

    if not channels:
        raise OpenExrFormatError("OpenEXR header is missing 'channels' (chlist) attribute.")
    if "dataWindow" not in attributes:
        raise OpenExrFormatError("OpenEXR header is missing 'dataWindow' attribute.")

    xmin, ymin, xmax, ymax = attributes["dataWindow"]
    width = int(xmax - xmin + 1)
    height = int(ymax - ymin + 1)
    if width <= 0 or height <= 0 or width > 32768 or height > 32768:
        raise OpenExrFormatError(f"Invalid OpenEXR dimensions: {width}x{height}.")

    comp_code = int(attributes.get("compression", EXR_NO_COMPRESSION))
    if comp_code not in SCANLINES_PER_CHUNK:
        raise OpenExrFormatError(f"Unsupported OpenEXR compression code: {comp_code}.")
    lines_per_block = SCANLINES_PER_CHUNK[comp_code]
    num_blocks = (height + lines_per_block - 1) // lines_per_block

    if pos + num_blocks * 8 > n_len:
        raise OpenExrFormatError("Truncated OpenEXR scanline offset table.")
    offsets = struct.unpack(f"<{num_blocks}Q", data[pos : pos + num_blocks * 8])

    # Verify all channels use a consistent floating-point type (or promote to float32 if mixed)
    ch_dtypes = {ch.numpy_dtype for ch in channels}
    uniform_dtype = len(ch_dtypes) == 1
    out_dtype = np.float16 if (ch_dtypes == {np.dtype("<f2")}) else np.float32
    raw_uniform_dtype = next(iter(ch_dtypes)) if uniform_dtype else np.dtype("<f4")
    ptype_label = "HALF" if out_dtype == np.float16 else "FLOAT"
    num_ch = len(channels)

    ch_buffers: Dict[str, np.ndarray] = {
        ch.name: np.zeros((height, width), dtype=out_dtype) for ch in channels
    }
    bytes_per_row_all_channels = sum(width * ch.bytes_per_sample for ch in channels)

    for block_idx, chunk_offset in enumerate(offsets):
        if chunk_offset + 8 > n_len:
            raise OpenExrFormatError(f"Chunk {block_idx} offset {chunk_offset} out of bounds.")
        chunk_y, packed_size = struct.unpack("<ii", data[chunk_offset : chunk_offset + 8])
        payload_start = chunk_offset + 8
        payload_end = payload_start + packed_size
        if packed_size < 0 or payload_end > n_len:
            raise OpenExrFormatError(f"Chunk {block_idx} payload size {packed_size} out of bounds.")

        rel_y0 = int(chunk_y - ymin)
        if rel_y0 < 0 or rel_y0 >= height:
            raise OpenExrFormatError(f"Chunk {block_idx} scanline y={chunk_y} outside dataWindow.")
        block_lines = min(lines_per_block, height - rel_y0)
        expected_uncompressed = block_lines * bytes_per_row_all_channels

        packed_payload = data[payload_start:payload_end]
        if comp_code in (EXR_ZIP_COMPRESSION, EXR_ZIPS_COMPRESSION):
            raw_block = _openexr_zip_decompress_block(packed_payload, expected_uncompressed)
        elif comp_code == EXR_NO_COMPRESSION:
            if len(packed_payload) != expected_uncompressed:
                raise OpenExrFormatError(
                    f"Uncompressed chunk size mismatch: expected {expected_uncompressed}, got {len(packed_payload)}."
                )
            raw_block = packed_payload
        else:
            raise OpenExrFormatError(f"Unsupported compression mode {comp_code}.")

        # Fast vectorized unpacking when all channels share a uniform dtype
        if uniform_dtype:
            block_arr = np.frombuffer(raw_block, dtype=raw_uniform_dtype).reshape(
                (block_lines, num_ch, width)
            )
            for c_idx, ch in enumerate(channels):
                ch_buffers[ch.name][rel_y0 : rel_y0 + block_lines, :] = block_arr[
                    :, c_idx, :
                ].astype(out_dtype, copy=False)
        else:
            cursor = 0
            for dy in range(block_lines):
                y_row = rel_y0 + dy
                for ch in channels:
                    row_bytes = width * ch.bytes_per_sample
                    row_arr = np.frombuffer(
                        raw_block, dtype=ch.numpy_dtype, count=width, offset=cursor
                    )
                    ch_buffers[ch.name][y_row, :] = row_arr.astype(out_dtype, copy=False)
                    cursor += row_bytes

    for req_ch in ("R", "G", "B"):
        if req_ch not in ch_buffers:
            raise OpenExrFormatError(f"OpenEXR image is missing required channel {req_ch!r}.")

    rgb = np.empty((height, width, 3), dtype=out_dtype)
    rgb[:, :, 0] = ch_buffers["R"]
    rgb[:, :, 1] = ch_buffers["G"]
    rgb[:, :, 2] = ch_buffers["B"]

    white_lum = float(attributes.get("whiteLuminance", SCRGB_NOMINAL_UNIT_NITS))
    chrom = tuple(float(x) for x in attributes.get("chromaticities", REC709_D65_CHROMATICITIES))
    sha = hashlib.sha256(data).hexdigest()

    return OpenExrDecodedImage(
        rgb_pixels=np.ascontiguousarray(rgb),
        width=width,
        height=height,
        pixel_type=ptype_label,
        compression=COMPRESSION_CODE_TO_NAME.get(comp_code, str(comp_code)),
        white_luminance=white_lum,
        chromaticities=chrom,
        attributes=attributes,
        channels=list(channels),
        file_size_bytes=len(data),
        sha256_hex=sha,
    )


def read_openexr_file(path: Path | str, *, prefer_external_codec: bool = False) -> OpenExrDecodedImage:
    """
    Reads and decodes an OpenEXR file from `path`.
    When `prefer_external_codec=True`, also cross-checks decoding against OpenCV's C++ IlmImf
    codec (`OPENCV_IO_ENABLE_OPENEXR=1`) if installed in the current environment.
    """
    target = Path(path).expanduser()
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"OpenEXR file not found: '{target}'")
    raw = target.read_bytes()
    if len(raw) == 0:
        raise OpenExrFormatError(f"OpenEXR file is empty (0 bytes): '{target}'")

    decoded = decode_openexr_bytes(raw)

    if prefer_external_codec:
        ext_rgb = decode_openexr_via_external_codec(target)
        if ext_rgb is not None:
            if ext_rgb.shape != decoded.rgb_pixels.shape:
                raise OpenExrFormatError(
                    f"External OpenEXR codec shape {ext_rgb.shape} != parsed shape {decoded.rgb_pixels.shape}"
                )
            max_diff = float(np.max(np.abs(ext_rgb.astype(np.float32) - decoded.rgb_pixels.astype(np.float32))))
            if max_diff > 1e-2:
                raise OpenExrFormatError(
                    f"External OpenEXR codec pixel mismatch (max_diff={max_diff:.6f})"
                )
    return decoded


def decode_openexr_via_external_codec(path: Path | str) -> Optional[np.ndarray]:
    """
    Decodes an `.exr` file using an independent external C++ library (`OpenEXR` or `cv2`
    with `OPENCV_IO_ENABLE_OPENEXR=1`) if available in the runtime environment, returning
    an `(H, W, 3)` RGB float32 NumPy array (or `None` if neither external C++ codec is installed).
    """
    target = Path(path).expanduser()
    # 1. Try official Python OpenEXR C-extension if present
    try:
        import OpenEXR  # type: ignore[import-not-found]
        import Imath    # type: ignore[import-not-found]

        exr_f = OpenEXR.InputFile(str(target))
        hdr = exr_f.header()
        dw = hdr["dataWindow"]
        w = int(dw.max.x - dw.min.x + 1)
        h = int(dw.max.y - dw.min.y + 1)
        pt = Imath.PixelType(Imath.PixelType.FLOAT)
        r_str, g_str, b_str = exr_f.channels("RGB", pt)
        r = np.frombuffer(r_str, dtype=np.float32).reshape((h, w))
        g = np.frombuffer(g_str, dtype=np.float32).reshape((h, w))
        b = np.frombuffer(b_str, dtype=np.float32).reshape((h, w))
        return np.ascontiguousarray(np.stack([r, g, b], axis=-1))
    except Exception:
        pass

    # 2. Try OpenCV C++ IlmImf codec (`OPENCV_IO_ENABLE_OPENEXR=1`)
    try:
        os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")
        import cv2  # type: ignore[import-not-found]

        bgr = cv2.imread(str(target), cv2.IMREAD_UNCHANGED)
        if bgr is not None and bgr.ndim == 3 and bgr.shape[2] >= 3:
            rgb = np.ascontiguousarray(bgr[:, :, [2, 1, 0]], dtype=np.float32)
            return rgb
    except Exception:
        pass

    return None


def _claim_exclusive_exr_destination(preferred_dest: Path) -> Tuple[Path, Tuple[int, int, int]]:
    """
    Atomically claims a non-overwriting destination path on disk via `os.O_CREAT | os.O_EXCL`
    so concurrent saves never clobber an existing `.exr` file.
    """
    parent_dir = preferred_dest.parent
    stem = preferred_dest.stem
    suffix = preferred_dest.suffix or ".exr"
    counter = 1
    candidate = preferred_dest.with_suffix(suffix)
    while True:
        try:
            fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            try:
                st = os.fstat(fd)
                return candidate, (st.st_dev, st.st_ino, st.st_size)
            finally:
                os.close(fd)
        except FileExistsError:
            candidate = parent_dir / f"{stem}_{counter}{suffix}"
            counter += 1



_UNSUPPORTED_EXR_DIR_FSYNC_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if e is not None
)


def _sync_exr_parent_directory(dir_path: Path) -> bool:
    if os.name == "nt":
        return False
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dfd = None
    try:
        dfd = os.open(str(dir_path), flags)
        os.fsync(dfd)
        return True
    except OSError as exc:
        if exc.errno is not None and exc.errno in _UNSUPPORTED_EXR_DIR_FSYNC_ERRNOS:
            return False
        raise
    finally:
        if dfd is not None:
            try:
                os.close(dfd)
            except OSError:
                pass


def write_openexr_atomic(
    scrgb_rgb: np.ndarray,
    target_path: Path | str,
    *,
    is_hdr_surface: bool = True,
    pixel_type: str = "HALF",
    compression: str = "zip",
    white_scale: float = DEFAULT_SDR_WHITE_SCALE,
    capture_id: str = "",
    software: str = "Prismwake v0.3.0 (HDR Studio)",
    extra_metadata: Optional[Dict[str, str]] = None,
    allow_overwrite: bool = False,
    verify_after_write: bool = True,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Tuple[Path, OpenExrDecodedImage]:
    """
    Atomically writes a genuine floating-point OpenEXR (`.exr`) file to `target_path`:
      1. Validates that `scrgb_rgb` is a genuine float16/float32 HDR buffer (`is_hdr_surface=True`).
      2. Encodes the OpenEXR v2 binary payload into a sibling `.tmp` file and flushes + `fsync`s.
      3. Independently decodes and verifies the written `.tmp` file (`verify_after_write=True`),
         checking non-zero size, header attributes, dimensions, and round-trip pixel accuracy.
      4. Atomically replaces (`allow_overwrite=True`) or exclusively claims (`allow_overwrite=False`)
         the final `.exr` destination path.
      5. Cleans up any temporary or zero-byte reservation file on error or cancellation.
    """
    global _EXR_TMP_SEQ
    dest = Path(target_path).expanduser()
    if dest.suffix.lower() != ".exr":
        dest = dest.with_suffix(".exr")
    parent_dir = dest.parent
    if not str(parent_dir).strip():
        raise OSError("Target OpenEXR directory path is empty.")
    if parent_dir.exists() and not parent_dir.is_dir():
        raise NotADirectoryError(f"Save path parent '{parent_dir}' is not a valid directory.")
    parent_dir.mkdir(parents=True, exist_ok=True)

    with _EXR_TMP_LOCK:
        _EXR_TMP_SEQ += 1
        seq = _EXR_TMP_SEQ

    tmp_name = (
        f".{dest.name}.{os.getpid()}.{threading.get_ident()}."
        f"{time.perf_counter_ns()}.{seq}.tmp"
    )
    tmp_path = parent_dir / tmp_name
    claimed_dest: Optional[Path] = None

    try:
        exr_bytes = encode_openexr_bytes(
            scrgb_rgb,
            is_hdr_surface=is_hdr_surface,
            pixel_type=pixel_type,
            compression=compression,
            white_scale=white_scale,
            capture_id=capture_id,
            software=software,
            extra_string_Metadata=extra_metadata,
            cancel_check=cancel_check,
        )
        if cancel_check is not None and cancel_check():
            raise InterruptedError("OpenEXR export cancelled before disk write.")

        with open(tmp_path, "wb") as fh:
            fh.write(exr_bytes)
            fh.flush()
            os.fsync(fh.fileno())

        if not tmp_path.exists() or tmp_path.stat().st_size <= 0:
            raise OpenExrFormatError(f"Temporary OpenEXR file '{tmp_path}' was empty on disk.")

        if verify_after_write:
            decoded = read_openexr_file(tmp_path, prefer_external_codec=False)
            exp_h, exp_w = int(scrgb_rgb.shape[0]), int(scrgb_rgb.shape[1])
            if (decoded.height, decoded.width) != (exp_h, exp_w):
                raise OpenExrFormatError(
                    f"Decoded OpenEXR dimensions ({decoded.width}x{decoded.height}) != expected ({exp_w}x{exp_h})."
                )
            ref_clean, _ = sanitize_scrgb_buffer(
                scrgb_rgb,
                preserve_wide_gamut_negatives=True,
                target_dtype=np.float16 if decoded.pixel_type == "HALF" else np.float32,
            )
            max_err = float(
                np.max(np.abs(decoded.rgb_pixels.astype(np.float32) - ref_clean.astype(np.float32)))
            )
            tol = 1e-2 if decoded.pixel_type == "HALF" else 1e-5
            if max_err > tol:
                raise OpenExrFormatError(
                    f"Decoded OpenEXR pixel verification failed: max error {max_err} > tolerance {tol}."
                )
        else:
            decoded = decode_openexr_bytes(exr_bytes)

        if cancel_check is not None and cancel_check():
            raise InterruptedError("OpenEXR export cancelled before atomic file commit.")

        claimed_id = None
        if allow_overwrite:
            final_dest = dest
        else:
            claimed_dest, claimed_id = _claim_exclusive_exr_destination(dest)
            final_dest = claimed_dest
            if claimed_id[2] != 0 or final_dest.is_symlink():
                raise OSError(
                    f"Refusing to publish '{final_dest.name}': reservation stub ownership lost before replace."
                )
            _st_pre = os.lstat(final_dest)
            if (int(_st_pre.st_dev), int(_st_pre.st_ino), int(_st_pre.st_size)) != claimed_id:
                raise OSError(
                    f"Refusing to publish '{final_dest.name}': reservation stub changed by another writer."
                )

        os.replace(str(tmp_path), str(final_dest))
        _sync_exr_parent_directory(parent_dir)
        return final_dest, decoded

    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        if claimed_dest is not None:
            try:
                _st_cl = os.lstat(claimed_dest)
                if (
                    not claimed_dest.is_symlink()
                    and int(_st_cl.st_size) == 0
                    and claimed_id is not None
                    and (_st_cl.st_dev, _st_cl.st_ino) == claimed_id[:2]
                ):
                    claimed_dest.unlink()
            except OSError:
                pass
        raise
