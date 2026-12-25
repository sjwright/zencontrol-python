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
    assert zen._enrich_locks == {}


@pytest.mark.asyncio
async def test_discovery_log_caps_entries_and_evicts_oldest() -> None:
    from zencontrol.api.discovery import DiscoveryLog

    log = DiscoveryLog(max_entries=2, discovery_burst=None)
    await log.record(_event(ip="10.0.0.1", mac=b"\x02\x00\x00\x00\x00\x01", received_at=10.0))
    await log.record(_event(ip="10.0.0.2", mac=b"\x02\x00\x00\x00\x00\x02", received_at=5.0))
    await log.record(_event(ip="10.0.0.3", mac=b"\x02\x00\x00\x00\x00\x03", received_at=20.0))

    macs = {d.mac for d in log.discovered}
    assert macs == {"02:00:00:00:00:01", "02:00:00:00:00:03"}


@pytest.mark.asyncio
async def test_discovery_log_rate_limits_new_macs_refills_and_refreshes() -> None:
    from zencontrol.api.discovery import DiscoveryLog

    seen: list[str] = []

    async def on_discovered(d: DiscoveredController) -> None:
        seen.append(d.mac)

    # Zero burst with zero rate rejects all new MACs (does not disable limiting).
    zero_log = DiscoveryLog(max_entries=10, discovery_burst=0, discovery_rate=0.0)
    await zero_log.record(_event(ip="10.0.0.1", mac=b"\x02\x00\x00\x00\x00\x01", received_at=1.0))
    assert zero_log.discovered == []

    now = 100.0
    with patch("zencontrol.api.discovery.time.monotonic", side_effect=lambda: now):
        log = DiscoveryLog(max_entries=10, discovery_burst=2, discovery_rate=1.0)
        log.on_discovered = on_discovered

        for i in range(1, 6):
            await log.record(_event(ip=f"10.0.0.{i}", mac=bytes([0x02, 0, 0, 0, 0, i]), received_at=float(i)))

        assert len(log.discovered) == 2
        assert len(seen) == 2

        # Refreshing an already-known MAC still succeeds even when tokens are exhausted.
        await log.record(_event(ip="10.0.0.99", mac=b"\x02\x00\x00\x00\x00\x01", received_at=99.0))
        refreshed = log.get(mac="02:00:00:00:00:01")
        assert refreshed is not None
        assert refreshed.host == "10.0.0.99"
        assert refreshed.last_seen == 99.0

        # Advancing monotonic time refills one token so a new MAC is admitted again.
        now = 101.0
        await log.record(_event(ip="10.0.0.6", mac=b"\x02\x00\x00\x00\x00\x06", received_at=101.0))
        assert len(log.discovered) == 3
        assert len(seen) == 3


@pytest.mark.asyncio
async def test_enrich_discovered_bounds_concurrency_and_cleans_locks() -> None:
    from zencontrol.interface.const import Const

    zen = ZenControl()
    active = 0
    max_active = 0

    async def slow_label(temp: object) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return "Ctrl"

    items = [
        DiscoveredController(host=f"10.0.0.{i}", mac=f"02:00:00:00:00:{i:02x}", label=None)
        for i in range(1, 15)
    ]
    for item in items:
        zen.identities._entries[mac_key(item.mac)] = item

    with (
        patch.object(zen.commands, "query_controller_label", side_effect=slow_label),
        patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock),
    ):
        results = await asyncio.gather(*(zen.enrich_discovered(item) for item in items))

    assert len(results) == 14
    assert all(r.label == "Ctrl" for r in results)
    assert max_active <= Const.MAX_CONCURRENT_ENRICH_PROBES
    assert zen._enrich_locks == {}
    assert zen._discovery._lock_waiters == {}


@pytest.mark.asyncio
async def test_enrich_discovered_concurrent_same_key_and_cancellation_cleanup() -> None:
    zen = ZenControl()
    discovered = DiscoveredController(host="10.0.0.10", mac="02:00:00:00:00:10", label=None)
    zen.identities._entries[mac_key(discovered.mac)] = discovered

    started = asyncio.Event()
    gate = asyncio.Event()

    async def gated_label(temp: object) -> str:
        started.set()
        await gate.wait()
        return "Shared"

    with (
        patch.object(zen.commands, "query_controller_label", side_effect=gated_label) as query,
        patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock),
    ):
        t1 = asyncio.create_task(zen.enrich_discovered(discovered))
        await started.wait()
        t2 = asyncio.create_task(zen.enrich_discovered(discovered))
        t3 = asyncio.create_task(zen.enrich_discovered(discovered))
        await asyncio.sleep(0)
        # Cancel one waiter while it is blocked on the per-MAC lock.
        t3.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t3
        gate.set()
        r1, r2 = await asyncio.gather(t1, t2)

    assert r1.label == "Shared"
    assert r2.label == "Shared"
    query.assert_awaited_once()
    assert zen._enrich_locks == {}
    assert zen._discovery._lock_waiters == {}


@pytest.mark.asyncio
async def test_enrich_discovered_skips_non_discoverable_and_preserves_fresher_sighting() -> None:
    zen = ZenControl()
    public = DiscoveredController(host="8.8.8.8", mac="02:00:00:00:00:88", label=None)
    with patch.object(zen.commands, "query_controller_label", new_callable=AsyncMock) as query:
        result = await zen.enrich_discovered(public)
    assert result.label is None
    query.assert_not_awaited()

    # Sighting refreshed with newer last_seen during probe must not be clobbered.
    item = DiscoveredController(host="10.0.0.20", mac="02:00:00:00:00:20", label=None, first_seen=1.0, last_seen=1.0)
    zen.identities._entries[mac_key(item.mac)] = item

    async def refresh_during_probe(temp: object) -> str:
        zen.identities._entries[mac_key(item.mac)] = DiscoveredController(
            host="10.0.0.20", mac=item.mac, label=None, first_seen=1.0, last_seen=50.0
        )
        return "Office"

    with (
        patch.object(zen.commands, "query_controller_label", side_effect=refresh_during_probe),
        patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock),
    ):
        enriched = await zen.enrich_discovered(item)

    assert enriched.label == "Office"
    assert enriched.last_seen == 50.0
    stored = zen.identities.get(mac=item.mac)
    assert stored is not None and stored.last_seen == 50.0 and stored.label == "Office"

    # If host changed mid-probe, do not attach the old host's label to the new host.
    moved = DiscoveredController(host="10.0.0.21", mac="02:00:00:00:00:21", label=None, first_seen=1.0, last_seen=1.0)
    zen.identities._entries[mac_key(moved.mac)] = moved

    async def move_during_probe(temp: object) -> str:
        zen.identities._entries[mac_key(moved.mac)] = DiscoveredController(
            host="10.0.0.99", mac=moved.mac, label=None, first_seen=1.0, last_seen=60.0
        )
        return "OldHost"

    with (
        patch.object(zen.commands, "query_controller_label", side_effect=move_during_probe),
        patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock),
    ):
        after_move = await zen.enrich_discovered(moved)

    assert after_move.host == "10.0.0.99"
    assert after_move.label is None


@pytest.mark.asyncio
async def test_discover_filters_non_discoverable_and_honours_enrich_timeout() -> None:
    zen = ZenControl()
    zen.event_receiver._endpoint_factory = fake_endpoint_factory()

    async def inject_both() -> None:
        for _ in range(50):
            if zen.event_receiver.consumer_task is not None:
                break
            await asyncio.sleep(0.01)
        zen.event_receiver.inject(require_event(_frame(mac=b"\x02\x00\x00\x00\x00\x01"), ("192.168.1.50", 6969)))
        zen.event_receiver.inject(require_event(_frame(mac=b"\x02\x00\x00\x00\x00\x02"), ("8.8.8.8", 6969)))

    async def hang_forever(temp: object) -> str:
        await asyncio.sleep(30.0)
        return "Late"

    with (
        patch.object(zen.commands, "query_controller_label", side_effect=hang_forever),
        patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock),
    ):
        inject_task = asyncio.create_task(inject_both())
        found = await zen.discover(timeout=0.1, enrich_timeout=0.05)
        await inject_task

    assert [d.host for d in found] == ["192.168.1.50"]
    assert found[0].label is None
    assert zen._enrich_locks == {}


@pytest.mark.asyncio
async def test_discovery_log_defer_keeps_entry_for_manual_discover_and_reoffers() -> None:
    from zencontrol.api.discovery import DiscoveryLog

    now = 100.0
    offered: list[tuple[str, str]] = []

    with patch("zencontrol.api.discovery.time.monotonic", side_effect=lambda: now):
        log = DiscoveryLog(max_entries=10, discovery_burst=1, discovery_rate=0.0, defer_retry_interval=5.0)

        async def on_discovered(d: DiscoveredController) -> None:
            offered.append((d.mac, d.host))
            if d.host == "8.8.8.8":
                log.defer(mac=d.mac)

        log.on_discovered = on_discovered

        # First sighting from non-discoverable host consumes the 1 token and gets deferred.
        await log.record(_event(ip="8.8.8.8", mac=b"\x02\x00\x00\x00\x00\x01", received_at=10.0))
        assert offered == [("02:00:00:00:00:01", "8.8.8.8")]
        assert len(log.heard_since(10.0)) == 1  # stays visible to manual discover()

        # Same host inside cooldown does not spam callback.
        now = 101.0
        await log.record(_event(ip="8.8.8.8", mac=b"\x02\x00\x00\x00\x00\x01", received_at=11.0))
        assert len(offered) == 1

        # Same host after cooldown re-fires without consuming a discovery token.
        now = 106.0
        await log.record(_event(ip="8.8.8.8", mac=b"\x02\x00\x00\x00\x00\x01", received_at=12.0))
        assert len(offered) == 2

        # Host change to LAN IP re-fires immediately (even inside cooldown) and clears defer.
        now = 106.5
        await log.record(_event(ip="10.0.0.5", mac=b"\x02\x00\x00\x00\x00\x01", received_at=13.0))
        assert offered[-1] == ("02:00:00:00:00:01", "10.0.0.5")
        assert log.heard_since(13.0)[0].host == "10.0.0.5"


@pytest.mark.asyncio
async def test_discover_cancellation_cancels_probes_and_filters_post_enrich_public_host() -> None:
    zen = ZenControl()
    zen.event_receiver._endpoint_factory = fake_endpoint_factory()

    probe_started = asyncio.Event()
    probe_cancelled = asyncio.Event()

    async def inject_lan() -> None:
        for _ in range(50):
            if zen.event_receiver.consumer_task is not None:
                break
            await asyncio.sleep(0.01)
        zen.event_receiver.inject(require_event(_frame(mac=b"\x02\x00\x00\x00\x00\x01"), ("192.168.1.50", 6969)))

    async def slow_probe(temp: object) -> str:
        probe_started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            probe_cancelled.set()
            raise
        return "Late"

    with (
        patch.object(zen.commands, "query_controller_label", side_effect=slow_probe),
        patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock),
    ):
        inject_task = asyncio.create_task(inject_lan())
        disc_task = asyncio.create_task(zen.discover(timeout=0.05, enrich_timeout=5.0))
        await probe_started.wait()
        disc_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await disc_task
        await inject_task

    assert probe_cancelled.is_set()
    assert zen._enrich_locks == {}

    # Mid-probe move to a non-discoverable IP must not be returned by discover().
    async def move_to_public(temp: object) -> str:
        zen.identities._entries["02:00:00:00:00:01"] = DiscoveredController(
            host="8.8.8.8", mac="02:00:00:00:00:01", label=None, first_seen=1.0, last_seen=99.0
        )
        return "Moved"

    await zen.start()
    try:
        with (
            patch.object(zen.commands, "query_controller_label", side_effect=move_to_public),
            patch.object(zen.commands, "_invalidate_client", new_callable=AsyncMock),
        ):
            inject_task = asyncio.create_task(inject_lan())
            found = await zen.discover(timeout=0.05, enrich_timeout=1.0)
            await inject_task
        assert found == []
    finally:
        await zen.stop()
