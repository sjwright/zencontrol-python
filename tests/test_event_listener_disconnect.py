"""Unit tests for event-listener disconnect, start rollback, and teardown."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from helpers_endpoints import fake_endpoint_factory

from zencontrol.api.types import Transport
from zencontrol.exceptions import ZenConnectionError
from zencontrol.interface.interface import ZenControl


@pytest.mark.asyncio
async def test_start_timeout_rolls_back_session_resources() -> None:
    """A failed start must leave no wiring, leases, or owned tasks behind."""
    zen = ZenControl()
    zen.event_receiver._endpoint_factory = fake_endpoint_factory()
    zen.commands.set_tpi_event_unicast_address = AsyncMock()
    zen.commands.tpi_event_emit = AsyncMock(return_value=True)

    async def timeout(awaitable, *, timeout):
        awaitable.close()
        raise TimeoutError

    with patch("zencontrol.interface.interface.asyncio.wait_for", side_effect=timeout):
        with pytest.raises(ZenConnectionError, match="failed to connect"):
            await zen.start()

    assert zen.wiring is None
    assert zen._supervisor_task is None
    assert zen._keepalive_task is None
    assert zen.event_receiver.lease_count(Transport.MULTICAST) == 0
    assert zen.event_receiver.lease_count(Transport.UNICAST) == 0
    assert not zen.is_event_monitoring_active()


@pytest.mark.asyncio
async def test_intentional_stop_fires_on_disconnect_once() -> None:
    zen = ZenControl()
    zen.reconnect_min_delay = 10.0
    on_disconnect = AsyncMock()
    zen.callbacks.on_disconnect = on_disconnect
    zen.event_receiver._endpoint_factory = fake_endpoint_factory()
    zen.commands.set_tpi_event_unicast_address = AsyncMock()
    zen.commands.tpi_event_emit = AsyncMock(return_value=True)

    await zen.start()
    await zen.stop()

    on_disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_after_crash_does_not_double_notify() -> None:
    zen = ZenControl()
    zen.reconnect_min_delay = 10.0
    on_disconnect = AsyncMock()
    zen.callbacks.on_disconnect = on_disconnect
    zen.event_receiver._endpoint_factory = fake_endpoint_factory()
    zen.commands.set_tpi_event_unicast_address = AsyncMock()
    zen.commands.tpi_event_emit = AsyncMock(return_value=True)

    await zen.start()
    task = zen.event_receiver.consumer_task
    assert task is not None
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=1.0)
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.05)
    await zen.stop()

    on_disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_event_monitoring_is_idempotent() -> None:
    zen = ZenControl()
    zen.reconnect_min_delay = 10.0
    zen.event_receiver._endpoint_factory = fake_endpoint_factory()
    zen.commands.set_tpi_event_unicast_address = AsyncMock(return_value=None)
    zen.commands.tpi_event_emit = AsyncMock(return_value=True)

    await zen.start()
    assert zen.is_event_monitoring_active()

    await zen.stop()
    assert not zen.is_event_monitoring_active()

    await zen.stop()
    assert not zen.is_event_monitoring_active()
