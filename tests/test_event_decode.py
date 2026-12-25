"""Byte-literal tests for parse_frame and decode_zen_event (phase 1).

No sockets, no controllers, no event loop. Frames are built as literals with
an XOR checksum - never via a shared encoder that could agree with itself.
"""

from __future__ import annotations

import pytest

from zencontrol.api.event_decode import (
    AbsoluteInput,
    ButtonHold,
    ButtonPress,
    ColourChange,
    GroupLevelChange,
    GroupOccupied,
    IsOccupied,
    LevelChange,
    LevelChangeV2,
    ProfileChange,
    SceneChange,
    SystemVariableChange,
    ZenEventCode,
    decode_zen_event,
    ZenEventMask,
)
from zencontrol.io.event import ZenEvent, parse_frame

ADDR = ("192.168.1.10", 6969)
MAC = bytes([0x02, 0x00, 0x00, 0x00, 0x00, 0x01])


def _xor(buf: bytes) -> int:
    acc = 0
    for b in buf:
        acc ^= b
    return acc & 0xFF


def _frame(
    *,
    mac: bytes = MAC,
    target: int = 0,
    code: int,
    payload: bytes = b"",
    corrupt_checksum: bool = False,
    force_payload_len: int | None = None,
) -> bytes:
    body = (
        bytes([0x5A, 0x43])
        + mac
        + target.to_bytes(2, "big")
        + bytes([code, force_payload_len if force_payload_len is not None else len(payload)])
        + payload
    )
    checksum = _xor(body)
    if corrupt_checksum:
        checksum ^= 0xFF
    return body + bytes([checksum])


# ---------------------------------------------------------------------------
# parse_frame - envelope rejection paths
# ---------------------------------------------------------------------------


def test_parse_frame_accepts_valid_empty_payload() -> None:
    data = _frame(code=0x00, payload=b"\x03")
    event = parse_frame(data, ADDR)
    assert event is not None
    assert event.mac == MAC
    assert event.host == "192.168.1.10"
    assert event.code == 0x00
    assert event.target == 0
    assert event.payload == b"\x03"
    assert isinstance(event.code, int)
    assert not isinstance(event.code, ZenEventCode)


def test_parse_frame_rejects_too_short() -> None:
    assert parse_frame(b"ZC", ADDR) is None
    assert parse_frame(bytes(12), ADDR) is None


def test_parse_frame_rejects_bad_magic() -> None:
    data = _frame(code=0x00, payload=b"\x00")
    bad = bytes([0x00, 0x00]) + data[2:]
    assert parse_frame(bad, ADDR) is None


def test_parse_frame_rejects_bad_checksum() -> None:
    data = _frame(code=0x00, payload=b"\x00", corrupt_checksum=True)
    assert parse_frame(data, ADDR) is None


def test_parse_frame_rejects_payload_length_mismatch() -> None:
    # Declared length 5 but only 1 payload byte before checksum
    data = _frame(code=0x00, payload=b"\x00", force_payload_len=5)
    assert parse_frame(data, ADDR) is None


def test_parse_frame_extracts_two_byte_target() -> None:
    data = _frame(target=0x0040, code=0x06, payload=b"\x01")
    event = parse_frame(data, ADDR)
    assert event is not None
    assert event.target == 64


# ---------------------------------------------------------------------------
# decode_zen_event - one typed dataclass per code
# ---------------------------------------------------------------------------


def _event(code: int, payload: bytes, target: int = 0) -> ZenEvent:
    return ZenEvent(
        mac=MAC,
        target=target,
        code=code,
        payload=payload,
        host="192.168.1.10",
        received_at=0.0,
    )


@pytest.mark.parametrize(
    ("code", "payload", "target", "expected"),
    [
        (0x00, b"\x02", 64, ButtonPress(target=64, instance=2)),
        (0x01, b"\x03", 65, ButtonHold(target=65, instance=3)),
        (0x02, b"\x01\x12\x34", 64, AbsoluteInput(target=64, instance=1, value=0x1234)),
        (0x03, b"\xfe", 5, LevelChange(target=5, level=0xFE)),
        (0x04, b"\x80", 64, GroupLevelChange(target=64, level=0x80)),
        (0x05, b"\x01\x01", 3, SceneChange(target=3, scene=1, active=True)),
        (0x05, b"\x02\x00", 67, SceneChange(target=67, scene=2, active=False)),
        (0x06, b"\x00\x01", 64, IsOccupied(target=64, instance=0)),
        (
            0x07,
            b"\x00\x00\x00\x2a\x00",
            7,
            SystemVariableChange(target=7, value=42),
        ),
        (0x08, b"\x20\x0b\xb8\x00\x00\x00\x00", 1, ColourChange(target=1, colour=b"\x20\x0b\xb8\x00\x00\x00\x00")),
        (0x09, b"\x00\x0f", 0, ProfileChange(profile=15)),
        (0x0A, b"\xff\x01", 64, GroupOccupied(target=64, occupied=True)),
        (0x0A, b"\xff\x00", 65, GroupOccupied(target=65, occupied=False)),
        (0x0B, b"\xfe\x00", 59, LevelChangeV2(target=59, current=0xFE, level=0)),
    ],
)
def test_decode_each_code(code: int, payload: bytes, target: int, expected: object) -> None:
    assert decode_zen_event(_event(code, payload, target)) == expected


def test_decode_sysvar_with_magnitude() -> None:
    # raw=5, magnitude=2 → 500
    assert decode_zen_event(_event(0x07, b"\x00\x00\x00\x05\x02", target=1)) == SystemVariableChange(target=1, value=500)


def test_system_variable_negative_magnitude_is_exact_decimal() -> None:
    # 3 x 10^-1 must be 0.3, not 0.30000000000000004
    assert decode_zen_event(_event(0x07, b"\x00\x00\x00\x03\xff", target=1)) == SystemVariableChange(target=1, value=0.3)
    assert decode_zen_event(_event(0x07, b"\xff\xff\xff\x85\xfe", target=1)) == SystemVariableChange(target=1, value=-1.23)


def test_decode_rejects_unknown_code() -> None:
    assert decode_zen_event(_event(0xFF, b"\x00")) is None


@pytest.mark.parametrize(
    ("code", "payload"),
    [
        (0x00, b""),
        (0x01, b""),
        (0x02, b"\x01\x00"),  # need 3
        (0x03, b""),
        (0x04, b""),
        (0x05, b"\x01"),  # need 2
        (0x06, b""),
        (0x06, b"\x00"),  # occupancy needs exactly 2
        (0x07, b"\x00\x00\x00\x01"),  # need 5
        (0x08, b""),
        (0x08, b"\x20"),  # colour needs 3-7
        (0x08, b"\x20" + bytes(7)),  # too long
        (0x09, b""),
        (0x09, b"\x0f"),  # profile needs exactly 2
        (0x0A, b"\xff"),  # need 2
        (0x0B, b"\xfe"),  # need 2
    ],
)
def test_decode_rejects_wrong_length_payload(code: int, payload: bytes) -> None:
    assert decode_zen_event(_event(code, payload)) is None


@pytest.mark.parametrize(
    ("code", "payload"),
    [
        (0x00, b"\x02\x00"),
        (0x01, b"\x03\xff"),
        (0x02, b"\x01\x12\x34\x00"),
        (0x03, b"\xfe\x00"),
        (0x04, b"\x80\x00"),
        (0x05, b"\x01\x01\x00"),
        (0x06, b"\x00\x01\x00"),
        (0x07, b"\x00\x00\x00\x2a\x00\x00"),
        (0x09, b"\x00\x0f\x00"),
        (0x0A, b"\xff\x01\x00"),
        (0x0B, b"\xfe\x00\x00"),
    ],
)
def test_decode_rejects_trailing_junk(code: int, payload: bytes) -> None:
    assert decode_zen_event(_event(code, payload)) is None


def test_decode_rejects_sysvar_out_of_range_target() -> None:
    assert decode_zen_event(_event(0x07, b"\x00\x00\x00\x01\x00", target=148)) is None
    assert decode_zen_event(_event(0x07, b"\x00\x00\x00\x01\x00", target=200)) is None


@pytest.mark.parametrize(
    ("code", "payload"),
    [
        (0x00, b"\x20"),  # BUTTON_PRESS instance 32 (>= MAX_INSTANCE)
        (0x00, b"\xff"),
        (0x01, b"\x20"),  # BUTTON_HOLD instance 32
        (0x02, b"\x20\x00\x01"),  # ABSOLUTE_INPUT instance 32
        (0x06, b"\x20\x01"),  # IS_OCCUPIED instance 32
        (0x05, b"\x10\x01"),  # SCENE_CHANGE scene 16 (>= MAX_DALI_SCENE)
        (0x05, b"\xff\x01"),
    ],
)
def test_decode_rejects_out_of_range_instance_and_scene(code: int, payload: bytes) -> None:
    assert decode_zen_event(_event(code, payload, target=64)) is None


def test_decode_accepts_upper_valid_instance_and_dali_scene() -> None:
    assert decode_zen_event(_event(0x00, b"\x1f", target=64)) == ButtonPress(target=64, instance=31)
    assert decode_zen_event(_event(0x05, b"\x0f\x01", target=64)) == SceneChange(target=64, scene=15, active=True)


def test_all_events_excludes_deprecated_and_unused_codes() -> None:
    mask = ZenEventMask.all_events()
    assert ZenEventMask.LEVEL_CHANGE not in mask
    assert ZenEventMask.GROUP_LEVEL_CHANGE not in mask
    assert ZenEventMask.GROUP_OCCUPIED not in mask
    assert ZenEventMask.LEVEL_CHANGE_V2 in mask
    assert ZenEventMask.IS_OCCUPIED in mask
    bits = int(mask)
    assert bits & (1 << ZenEventCode.LEVEL_CHANGE) == 0
    assert bits & (1 << ZenEventCode.GROUP_LEVEL_CHANGE) == 0
    assert bits & (1 << ZenEventCode.GROUP_OCCUPIED) == 0
    assert bits & (1 << ZenEventCode.LEVEL_CHANGE_V2) != 0


def test_io_has_no_event_code_vocabulary() -> None:
    """I7a: io/ must not define or import ZenEventCode."""
    import zencontrol.io.event as event_mod

    assert not hasattr(event_mod, "ZenEventCode")
    assert "ZenEventCode" not in event_mod.__dict__
    source = open(event_mod.__file__, encoding="utf-8").read()
    assert "from zencontrol.api" not in source
    assert "BUTTON_PRESS" not in source
    assert "LEVEL_CHANGE" not in source
