"""Unit tests for multicast controller discovery (identity only)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from helpers_endpoints import fake_endpoint_factory, require_event

from zencontrol import ZenControl
from zencontrol.api.event_router import ZenEventReceiver
from zencontrol.api.models import DiscoveredController, mac_key
from zencontrol.exceptions import ZenTimeoutError
from zencontrol.io.event import ZenEvent


def _xor(buf: bytes) -> int:
    acc = 0
    for b in buf:
        acc ^= b
    return acc & 0xFF


def _frame(
    *,
    mac: bytes = b"\x02\x00\x00\x00\x00\x01",
    target: int = 64,
    code: int = 0x00,
    payload: bytes = b"\x01",
) -> bytes:
    body = bytes([0x5A, 0x43]) + mac + target.to_bytes(2, "big") + bytes([code, len(payload)]) + payload
    return body + bytes([_xor(body)])


def _event(
    *,
    ip: str = "192.168.1.50",
    mac: bytes = b"\x02\x00\x00\x00\x00\x01",
    code: int = 1,
    received_at: float = 0.0,
) -> ZenEvent:
    return ZenEvent(
        mac=mac,
        target=0,
        code=code,
        payload=b"\x00",
        host=ip,
        received_at=received_at,
    )


@pytest.mark.asyncio
async def test_second_packet_from_same_mac_refreshes_last_seen() -> None:
    receiver = ZenEventReceiver()
    await receiver.handle(_event(received_at=1.0))
    first = receiver.identities.discovered[0]
    await receiver.handle(_event(ip="192.168.1.99", received_at=10.0))
    await receiver.handle(_event(ip="192.168.1.50", mac=b"\xaa\xbb\xcc\xdd\xee\xff", received_at=2.0))

    # One entry per MAC (same MAC from different IP still one; new MAC is second)
    assert len(receiver.identities.discovered) == 2
    refreshed = next(d for d in receiver.identities.discovered if d.mac == first.mac)
    assert refreshed.host == "192.168.1.99"
    assert refreshed.last_seen == 10.0
    assert refreshed.first_seen == first.first_seen
    assert receiver.identities.heard_since(10.0) == [refreshed]
    assert len(receiver.identities.heard_since(0.0)) == 2


@pytest.mark.asyncio
async def test_close_clears_discovered() -> None:
    receiver = ZenEventReceiver()
    await receiver.handle(_event())
    assert len(receiver.identities.discovered) == 1
    await receiver.close()
    assert receiver.identities.discovered == []


def test_mac_key_normalises_separators() -> None:
    assert mac_key("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    assert mac_key("aa:bb:cc:dd:ee:ff") == "AA:BB:CC:DD:EE:FF"
    assert mac_key(bytes.fromhex("aabbccddeeff")) == "AA:BB:CC:DD:EE:FF"


@pytest.mark.asyncio
async def test_discover_started_here_returns_results_after_teardown() -> None:
    """HA initial flow: discover starts+stops the stack; must snapshot before close()."""
    zen = ZenControl()
    zen.event_receiver._endpoint_factory = fake_endpoint_factory()

    async def inject_during_window() -> None:
        # Wait until discover has started the consumer, then emit.
        for _ in range(50):
            if zen.event_receiver.consumer_task is not None:
                break
            await asyncio.sleep(0.01)
        zen.event_receiver.inject(require_event(_frame(), ("192.168.1.50", 6969)))
        for _ in range(20):
            if zen.event_receiver.identities.discovered:
                return
            await asyncio.sleep(0)

    with patch.object(
        zen.commands,
        "query_controller_label",
        new_callable=AsyncMock,
        return_value="Kitchen",
    ):
        with patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock):
            inject_task = asyncio.create_task(inject_during_window())
            found = await zen.discover(timeout=0.3)
            await inject_task

    assert len(found) == 1
    assert found[0].mac == "02:00:00:00:00:01"
    assert found[0].label == "Kitchen"
    # Teardown cleared the receiver cache - return value must not depend on it.
    assert zen.discovered_controllers == []


@pytest.mark.asyncio
async def test_enrich_discovered_queries_label_via_temp_name() -> None:
    zen = ZenControl()
    discovered = DiscoveredController(
        host="192.168.1.50",
        mac="02:00:00:00:00:01",
        label=None,
        port=5108,
        first_seen=1.0,
    )
    zen.identities._entries["02:00:00:00:00:01"] = discovered

    with patch.object(
        zen.commands,
        "query_controller_label",
        new_callable=AsyncMock,
        return_value="Kitchen",
    ) as query:
        with patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock) as invalidate:
            enriched = await zen.enrich_discovered(discovered)

    query.assert_awaited_once()
    temp = query.await_args.args[0]
    assert temp.name == "_discover_020000000001"
    assert temp.host == "192.168.1.50"
    assert temp.mac == "02:00:00:00:00:01"
    invalidate.assert_awaited_once_with(temp)
    assert enriched.label == "Kitchen"
    assert zen.discovered_controllers[0].label == "Kitchen"
    assert zen.controllers == []


@pytest.mark.asyncio
async def test_enrich_discovered_keeps_identity_on_timeout() -> None:
    zen = ZenControl()
    discovered = DiscoveredController(
        host="192.168.1.50",
        mac="02:00:00:00:00:01",
        label=None,
    )
    zen.identities._entries["02:00:00:00:00:01"] = discovered

    with patch.object(
        zen.commands,
        "query_controller_label",
        new_callable=AsyncMock,
        side_effect=ZenTimeoutError("offline"),
    ):
        with patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock):
            enriched = await zen.enrich_discovered(discovered)

    assert enriched.label is None
    assert zen.discovered_controllers[0].label is None
