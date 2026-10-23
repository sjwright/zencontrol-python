"""Unit tests for Cluster B lifecycle (aclose, task tracking, instance caches)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from zencontrol import ZenControl
from zencontrol.api.models import ZenAddress
from zencontrol.api.types import ZenAddressType


@pytest.mark.asyncio
async def test_zencontrol_async_context_manager_calls_aclose() -> None:
    with patch.object(ZenControl, "aclose", new_callable=AsyncMock) as aclose:
        async with ZenControl() as zen:
            assert isinstance(zen, ZenControl)
        aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_remove_controller_closes_client_and_purges_cache() -> None:
    zen = ZenControl()
    ctrl_a = zen.add_controller(id=1, name="ctrl-a", label="A", host="127.0.0.1", port=5108)
    ctrl_b = zen.add_controller(id=2, name="ctrl-b", label="B", host="127.0.0.2", port=5108)
    fake_client = MagicMock()
    fake_client.close = AsyncMock()
    zen.commands.set_client(ctrl_a, fake_client)
    address = ZenAddress(ctrl=ctrl_a, type=ZenAddressType.ECG, number=1)
    zen.ctx.light(address)
    assert ("ctrl-a", 1) in zen.ctx.registry.lights
    zen._ecd_instances_by_controller["ctrl-a"] = []
    zen._ecd_instances_by_controller["ctrl-b"] = []

    # Stale dispatch-tail entry must not survive remove.
    async def _noop() -> None:
        return None

    zen._dispatcher.tail["ctrl-a"] = asyncio.create_task(_noop())
    zen._dispatcher.tail["ctrl-b"] = asyncio.create_task(_noop())

    await zen.remove_controller(ctrl_a)

    fake_client.close.assert_awaited()
    assert zen.commands.client_for(ctrl_a) is None
    assert zen.controllers == [ctrl_b]
    assert "ctrl-a" not in zen.ctx.registry.controllers
    assert ("ctrl-a", 1) not in zen.ctx.registry.lights
    assert "ctrl-b" in zen.ctx.registry.controllers
    assert "ctrl-a" not in zen._dispatcher.tail
    assert "ctrl-b" in zen._dispatcher.tail
    # A later re-add (e.g. HA entry reload) must rescan ECD instances.
    assert "ctrl-a" not in zen._ecd_instances_by_controller
    assert "ctrl-b" in zen._ecd_instances_by_controller

    await zen.aclose()
    assert zen._dispatcher.tail == {}


@pytest.mark.asyncio
async def test_aclose_closes_clients_and_clears_instances() -> None:
    zen = ZenControl()
    ctrl = zen.add_controller(
        id=1,
        name="ctrl-a",
        label="Ctrl A",
        host="127.0.0.1",
        port=5108,
    )
    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.close = AsyncMock()
    zen.commands.set_client(ctrl, fake_client)

    address = ZenAddress(ctrl=ctrl, type=ZenAddressType.ECG, number=1)
    zen.ctx.light(address)
    assert ("ctrl-a", 1) in zen.ctx.registry.lights
    assert "ctrl-a" in zen.ctx.registry.controllers

    await zen.aclose()

    fake_client.close.assert_awaited()
    assert zen.commands.client_for(ctrl) is None
    assert zen.ctx.registry.lights == {}
    assert zen.ctx.registry.controllers == {}


@pytest.mark.asyncio
async def test_aclose_cancels_tracked_background_tasks() -> None:
    zen = ZenControl()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def long_running() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = zen.ctx.track_task(long_running())
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert task in zen.ctx._background_tasks

    await zen.aclose()

    assert task.cancelled() or task.done()
    await asyncio.wait_for(cancelled.wait(), timeout=1.0)
    assert zen.ctx._background_tasks == set()


@pytest.mark.asyncio
async def test_stop_does_not_clear_entity_caches() -> None:
    zen = ZenControl()
    ctrl = zen.add_controller(
        id=1,
        name="ctrl-b",
        label="Ctrl B",
        host="127.0.0.1",
        port=5108,
    )
    address = ZenAddress(ctrl=ctrl, type=ZenAddressType.ECG, number=2)
    zen.ctx.light(address)

    # stop without ever starting should be a no-op for disconnect
    await zen.stop()

    assert ("ctrl-b", 2) in zen.ctx.registry.lights
    assert "ctrl-b" in zen.ctx.registry.controllers
    await zen.aclose()


def test_clear_entity_caches_clears_context_registry() -> None:
    zen = ZenControl()
    zen.ctx.registry.controllers["x"] = MagicMock()
    zen.ctx.registry.lights[("x", 0)] = MagicMock()
    zen.ctx.registry.groups[("x", 0)] = MagicMock()

    zen.clear_entity_caches()

    assert zen.ctx.registry.controllers == {}
    assert zen.ctx.registry.lights == {}
    assert zen.ctx.registry.groups == {}


def test_add_controller_rejects_duplicate_name() -> None:
    zen = ZenControl()
    zen.add_controller(id=1, name="ctrl-a", label="A", host="127.0.0.1")
    with pytest.raises(ValueError, match="already added"):
        zen.add_controller(id=2, name="ctrl-a", label="A", host="127.0.0.1")
    assert len(zen.controllers) == 1


@pytest.mark.asyncio
async def test_controller_refresh_fires_profile_change_only_on_change() -> None:
    zen = ZenControl()
    ctrl = zen.add_controller(id=1, name="ctrl-a", label="A", host="127.0.0.1", port=5108)
    seen: list[int] = []

    async def on_profile(profile) -> None:
        seen.append(profile.number)

    zen.callbacks.profile_change = on_profile
    zen.commands.query_current_profile_number = AsyncMock(return_value=3)  # type: ignore[method-assign]

    await ctrl.refresh_state_from_controller()
    await ctrl.refresh_state_from_controller()
    assert seen == [3]
    assert ctrl.profile is zen.ctx.profile(ctrl, 3)

    zen.commands.query_current_profile_number = AsyncMock(return_value=None)  # type: ignore[method-assign]
    await ctrl.refresh_state_from_controller()
    assert seen == [3]

    await zen.aclose()


@pytest.mark.asyncio
async def test_event_source_for_reports_binding_last_host() -> None:
    zen = ZenControl()
    ctrl = zen.add_controller(id=1, name="ctrl-a", label="A", host="127.0.0.1", port=5108)
    assert zen.event_source_for(ctrl) is None

    binding = MagicMock(last_host="10.0.0.99")
    zen._wiring = MagicMock()
    zen._wiring.get.return_value = binding
    assert zen.event_source_for(ctrl) == "10.0.0.99"
    assert zen.event_source_for("ctrl-a") == "10.0.0.99"

    zen._wiring.get.return_value = None
    assert zen.event_source_for(ctrl) is None
    zen._wiring = None
    await zen.aclose()
