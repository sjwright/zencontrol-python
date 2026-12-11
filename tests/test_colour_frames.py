"""DALI_COLOUR fixed-length framing (type + 7 colour-data bytes)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from zencontrol import ZenRgbColour, ZenTcColour, ZenXyColour, colour_from_bytes
from zencontrol.api.commands import CMD, ZenCommandClient
from zencontrol.api.const import Const
from zencontrol.api.models import ZenController
from zencontrol.io.models import ZenRequest, ZenRequestType


@pytest.mark.asyncio
async def test_send_colour_pads_to_fixed_frame() -> None:
    client = ZenCommandClient()
    client._send_packet = AsyncMock()  # type: ignore[method-assign]
    ctrl = ZenController(id="t", name="t", label="t", host="127.0.0.1", port=5108)

    await client._send_colour(ctrl, CMD.DALI_COLOUR, 0x05, ZenTcColour(kelvin=4000), level=0xFF)

    req = client._send_packet.await_args.args[1]
    assert isinstance(req, ZenRequest)
    assert req.request_type == ZenRequestType.DALI_COLOUR
    assert len(req.data) == 2 + 1 + Const.COLOUR_DATA_LEN
    assert req.data == bytes([0x05, 0xFF, 0x20, 0x0F, 0xA0, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])


def test_colour_from_bytes_accepts_padded_forms() -> None:
    assert colour_from_bytes(bytes([0x20, 0x0F, 0xA0, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])) == ZenTcColour(kelvin=4000)
    assert colour_from_bytes(bytes([0x10, 0x00, 0x09, 0x00, 0x08, 0xFF, 0xFF, 0xFF])) == ZenXyColour(x=9, y=8)
    rgb = ZenRgbColour(r=1, g=2, b=3, w=4, a=5, f=6)
    assert colour_from_bytes(bytes([0x80, 1, 2, 3, 4, 5, 6, 0xFF])) == rgb
    # Narrow COLOUR_CHANGED_EVENT still works
    assert colour_from_bytes(bytes([0x80, 10, 20, 30])) == ZenRgbColour(r=10, g=20, b=30)
