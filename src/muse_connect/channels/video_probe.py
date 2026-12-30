"""Pure-stdlib MP4/MOV dimension probing for Telegram sendVideo.

Telegram guesses the aspect ratio when width/height are omitted, which
stretches videos carrying rotation metadata or non-square pixels (SAR).
The NAS container has no ffprobe/ffmpeg, so this parses the ISO-BMFF box
structure directly: coded size from the stsd visual sample entry, SAR from
the pasp box, rotation from the tkhd matrix, duration from mvhd.

Only box headers and small metadata boxes are read (seeking over mdat), so
moov-at-end files work without loading the whole file. Any failure returns
None / empty fields; callers must send without dimensions in that case.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_MAX_BOXES = 4096
_MAX_READ = 64 * 1024


@dataclass(frozen=True)
class VideoInfo:
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    moov_before_mdat: bool = False


def probe_video(source: str | Path | bytes) -> VideoInfo | None:
    """Return display dimensions/duration for an MP4/MOV, or None.

    Never raises: unreadable or non-BMFF input (WebM/MKV included) is None.
    """
    try:
        if isinstance(source, (bytes, bytearray)):
            return _probe(io.BytesIO(bytes(source)))
        with open(source, "rb") as handle:
            return _probe(handle)
    except Exception:
        return None


def _read_exact(handle: BinaryIO, size: int) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise ValueError("truncated")
    return data


def _box_header(handle: BinaryIO, pos: int, end: int) -> tuple[bytes, int, int] | None:
    """(type, payload_start, box_end) for the box at pos, or None if invalid."""
    if pos + 8 > end:
        return None
    handle.seek(pos)
    raw = handle.read(8)
    if len(raw) != 8:
        return None
    size, box_type = struct.unpack(">I4s", raw)
    header = 8
    if size == 1:
        raw = handle.read(8)
        if len(raw) != 8:
            return None
        size = struct.unpack(">Q", raw)[0]
        header = 16
    elif size == 0:
        size = end - pos
    if size < header or pos + size > end:
        return None
    return box_type, pos + header, pos + size


def _children(handle: BinaryIO, start: int, end: int):
    pos = start
    for _ in range(_MAX_BOXES):
        if pos >= end:
            return
        header = _box_header(handle, pos, end)
        if header is None:
            return
        box_type, payload, box_end = header
        yield box_type, payload, box_end
        pos = box_end


def _payload(handle: BinaryIO, start: int, end: int, limit: int = _MAX_READ) -> bytes:
    handle.seek(start)
    return _read_exact(handle, min(end - start, limit))


def _mvhd_duration(handle: BinaryIO, start: int, end: int) -> int | None:
    data = _payload(handle, start, end, 32)
    if len(data) < 20:
        return None
    version = data[0]
    if version == 1:
        if len(data) < 32:
            return None
        timescale, duration = struct.unpack(">IQ", data[20:32])
        unknown = duration == 0xFFFFFFFFFFFFFFFF
    elif version == 0:
        timescale, duration = struct.unpack(">II", data[12:20])
        unknown = duration == 0xFFFFFFFF
    else:
        return None
    if not timescale or not duration or unknown:
        return None
    seconds = round(duration / timescale)
    return seconds if seconds > 0 else None


def _tkhd(handle: BinaryIO, start: int, end: int) -> dict | None:
    data = _payload(handle, start, end, 128)
    if len(data) < 4:
        return None
    version, flags = data[0], int.from_bytes(data[1:4], "big")
    matrix_at = 52 if version == 1 else 40
    if version not in (0, 1) or len(data) < matrix_at + 44:
        return None
    matrix = struct.unpack(">9i", data[matrix_at:matrix_at + 36])
    width, height = struct.unpack(
        ">II", data[matrix_at + 36:matrix_at + 44]
    )
    return {
        "enabled": bool(flags & 0x1),
        # a, b, c, d of the 3x3 matrix, 16.16 fixed point.
        "abcd": tuple(v / 65536 for v in (matrix[0], matrix[1], matrix[3], matrix[4])),
        "width": width / 65536,
        "height": height / 65536,
    }


def _stsd(handle: BinaryIO, start: int, end: int) -> dict | None:
    """Coded size + SAR from the first visual sample entry."""
    data = _payload(handle, start, end)
    if len(data) < 16:
        return None
    entry_count = struct.unpack(">I", data[4:8])[0]
    if not entry_count:
        return None
    entry_size = struct.unpack(">I", data[8:12])[0]
    if entry_size < 8 + 78 or 8 + entry_size > len(data) + (end - start - len(data)):
        # Entry may extend past our capped read; width/height sit early.
        if len(data) < 8 + 36:
            return None
    entry = data[8:]
    # VisualSampleEntry: width/height at payload offset 24, child boxes at 78.
    width, height = struct.unpack(">HH", entry[8 + 24:8 + 28])
    if not width or not height:
        return None
    sar = None
    child_start = 8 + 78
    entry_end = min(entry_size, len(entry))
    pos = child_start
    for _ in range(64):
        if pos + 8 > entry_end:
            break
        size, box_type = struct.unpack(">I4s", entry[pos:pos + 8])
        if size < 8 or pos + size > entry_end:
            break
        if box_type == b"pasp" and size >= 16:
            h_spacing, v_spacing = struct.unpack(
                ">II", entry[pos + 8:pos + 16]
            )
            if h_spacing and v_spacing:
                sar = (h_spacing, v_spacing)
            break
        pos += size
    return {"width": width, "height": height, "sar": sar}


def _trak(handle: BinaryIO, start: int, end: int) -> dict | None:
    tkhd = None
    handler = None
    stsd = None
    mdhd_duration = None
    for box_type, payload, box_end in _children(handle, start, end):
        if box_type == b"tkhd":
            tkhd = _tkhd(handle, payload, box_end)
        elif box_type == b"mdia":
            for sub_type, sub_payload, sub_end in _children(handle, payload, box_end):
                if sub_type == b"hdlr":
                    data = _payload(handle, sub_payload, sub_end, 16)
                    if len(data) >= 12:
                        handler = data[8:12]
                elif sub_type == b"mdhd":
                    mdhd_duration = _mvhd_duration(handle, sub_payload, sub_end)
                elif sub_type == b"minf":
                    for m_type, m_payload, m_end in _children(handle, sub_payload, sub_end):
                        if m_type != b"stbl":
                            continue
                        for s_type, s_payload, s_end in _children(handle, m_payload, m_end):
                            if s_type == b"stsd":
                                stsd = _stsd(handle, s_payload, s_end)
    if handler != b"vide":
        return None
    return {"tkhd": tkhd, "stsd": stsd, "mdhd_duration": mdhd_duration}


def _display_size(track: dict) -> tuple[int, int] | None:
    tkhd, stsd = track["tkhd"], track["stsd"]
    width = height = None
    if stsd and stsd["sar"]:
        h_spacing, v_spacing = stsd["sar"]
        width = round(stsd["width"] * h_spacing / v_spacing)
        height = stsd["height"]
    elif tkhd and tkhd["width"] > 0 and tkhd["height"] > 0:
        # tkhd holds pre-rotation display size (SAR already applied).
        width, height = round(tkhd["width"]), round(tkhd["height"])
    elif stsd:
        width, height = stsd["width"], stsd["height"]
    if not width or not height:
        return None
    if tkhd:
        a, b, c, d = tkhd["abcd"]
        near = lambda v, target: abs(v - target) < 0.01  # noqa: E731
        if near(a, 0) and near(d, 0) and abs(abs(b) - 1) < 0.01 and abs(abs(c) - 1) < 0.01:
            width, height = height, width  # 90/270 degree rotation
        elif not (
            (abs(abs(a) - 1) < 0.01 and abs(abs(d) - 1) < 0.01 and near(b, 0) and near(c, 0))
        ):
            return None  # Arbitrary transform: do not guess dimensions.
    return width, height


def _probe(handle: BinaryIO) -> VideoInfo | None:
    handle.seek(0, io.SEEK_END)
    file_size = handle.tell()
    if file_size < 8:
        return None
    moov = None
    first_mdat = None
    for box_type, payload, box_end in _children(handle, 0, file_size):
        if box_type == b"mdat" and first_mdat is None:
            first_mdat = payload
        elif box_type == b"moov":
            moov = (payload, box_end)
            break
    if moov is None:
        return None
    duration = None
    tracks = []
    for box_type, payload, box_end in _children(handle, moov[0], moov[1]):
        if box_type == b"mvhd":
            duration = _mvhd_duration(handle, payload, box_end)
        elif box_type == b"trak":
            track = _trak(handle, payload, box_end)
            if track:
                tracks.append(track)
    if not tracks and duration is None:
        return None
    track = next(
        (t for t in tracks if t["tkhd"] and t["tkhd"]["enabled"]),
        tracks[0] if tracks else None,
    )
    size = _display_size(track) if track else None
    if duration is None and track:
        duration = track["mdhd_duration"]
    return VideoInfo(
        width=size[0] if size else None,
        height=size[1] if size else None,
        duration=duration,
        moov_before_mdat=first_mdat is None or moov[0] < first_mdat,
    )
