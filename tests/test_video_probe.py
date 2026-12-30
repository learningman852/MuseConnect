"""Video dimension probing: rotation, SAR, faststart, malformed input."""

import struct

from muse_connect.channels.video_probe import probe_video


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, box_type) + payload


def _mvhd(timescale: int = 1000, duration: int = 2500) -> bytes:
    payload = b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, duration)
    return _box(b"mvhd", payload + b"\x00" * 80)


def _tkhd(width: int, height: int, abcd=(1, 0, 0, 1)) -> bytes:
    a, b, c, d = (int(v * 65536) for v in abcd)
    matrix = struct.pack(">9i", a, b, 0, c, d, 0, 0, 0, 0x40000000)
    payload = (
        b"\x00\x00\x00\x07"  # version 0, enabled|in_movie|in_preview
        + struct.pack(">IIIII", 0, 0, 1, 0, 2500)
        + b"\x00" * 8
        + struct.pack(">hhhh", 0, 0, 0, 0)
        + matrix
        + struct.pack(">II", width << 16, height << 16)
    )
    return _box(b"tkhd", payload)


def _stsd(width: int, height: int, sar=None) -> bytes:
    entry_payload = (
        b"\x00" * 6
        + struct.pack(">H", 1)
        + b"\x00" * 16
        + struct.pack(">HH", width, height)
        + b"\x00" * 50
    )
    assert len(entry_payload) == 78
    if sar:
        entry_payload += _box(b"pasp", struct.pack(">II", *sar))
    entry = _box(b"avc1", entry_payload)
    return _box(b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + entry)


def _mp4(*, coded=(320, 180), tkhd_size=None, abcd=(1, 0, 0, 1), sar=None,
         faststart=False) -> bytes:
    tkhd_size = tkhd_size or coded
    hdlr = _box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 12)
    mdia = _box(b"mdia", hdlr + _box(b"minf", _box(b"stbl", _stsd(*coded, sar=sar))))
    trak = _box(b"trak", _tkhd(*tkhd_size, abcd=abcd) + mdia)
    moov = _box(b"moov", _mvhd() + trak)
    mdat = _box(b"mdat", b"\x00" * 64)
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2")
    return ftyp + (moov + mdat if faststart else mdat + moov)


def test_plain_dimensions_and_duration():
    info = probe_video(_mp4())
    assert (info.width, info.height, info.duration) == (320, 180, 2)
    assert info.moov_before_mdat is False


def test_rotation_90_swaps_dimensions():
    info = probe_video(_mp4(abcd=(0, 1, -1, 0)))
    assert (info.width, info.height) == (180, 320)


def test_rotation_180_keeps_dimensions():
    info = probe_video(_mp4(abcd=(-1, 0, 0, -1)))
    assert (info.width, info.height) == (320, 180)


def test_sar_applied_to_coded_width():
    # 720x576 coded, SAR 16:15 -> 768x576 display; tkhd already display-sized.
    info = probe_video(_mp4(coded=(720, 576), tkhd_size=(768, 576), sar=(16, 15)))
    assert (info.width, info.height) == (768, 576)


def test_sar_plus_rotation():
    info = probe_video(
        _mp4(coded=(720, 576), tkhd_size=(768, 576), sar=(16, 15), abcd=(0, 1, -1, 0))
    )
    assert (info.width, info.height) == (576, 768)


def test_faststart_detected():
    info = probe_video(_mp4(faststart=True))
    assert info.moov_before_mdat is True
    assert (info.width, info.height) == (320, 180)


def test_arbitrary_transform_gives_no_dimensions():
    info = probe_video(_mp4(abcd=(0.7071, 0.7071, -0.7071, 0.7071)))
    assert info is not None
    assert info.width is None and info.height is None


def test_garbage_and_truncated_return_none():
    assert probe_video(b"") is None
    assert probe_video(b"not a video at all........") is None
    assert probe_video(_mp4()[:40]) is None
    # Declared box size beyond EOF must not hang or crash.
    assert probe_video(struct.pack(">I4s", 10**9, b"moov") + b"\x00" * 32) is None
