"""Multicast discovery + command-plane label enrichment."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Protocol

from ..api import ZenController as SuperZenController
from ..api.commands import ZenCommandClient
from ..api.event_router import Lease, ZenEventReceiver
from ..api.discovery import DiscoveryLog
from ..api.models import DiscoveredController, mac_key
from ..api.types import Transport
from ..exceptions import ZenTimeoutError
from ..utils import is_discoverable_ip
from .const import Const


class DiscoveryHost(Protocol):
    """Minimal surface ControllerDiscovery needs from ZenControl."""

    logger: logging.Logger
    commands: ZenCommandClient
    identities: DiscoveryLog
    event_receiver: ZenEventReceiver
    _enrich_locks: dict[str, asyncio.Lock]

    def is_session_running(self) -> bool: ...
    async def start(self) -> None: ...
    async def stop(self) -> None: ...


class ControllerDiscovery:
    """Identity-log listen window plus optional label probe."""

    def __init__(self, host: DiscoveryHost) -> None:
        self._host = host
        self._lock_waiters: dict[str, int] = {}
        self._probe_semaphore = asyncio.Semaphore(Const.MAX_CONCURRENT_ENRICH_PROBES)

    async def enrich_discovered(self, discovered: DiscoveredController) -> DiscoveredController:
        """Probe QUERY_CONTROLLER_LABEL over the command plane and store the result.

        Discovery on the identity log is host/mac only. Call this (or
        discover(), which enriches its return value) when a distinct label
        is needed for UI listing. Uses a temporary controller name for the UDP
        client; does not register the controller.
        """
        h = self._host
        if discovered.label:
            return discovered

        key = mac_key(discovered.mac)
        lock = h._enrich_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            h._enrich_locks[key] = lock
        self._lock_waiters[key] = self._lock_waiters.get(key, 0) + 1
        try:
            async with lock:
                current = h.identities.get(mac=discovered.mac) or discovered
                if current.label:
                    return current
                if not is_discoverable_ip(current.host):
                    h.logger.debug(
                        "Skipping label probe for non-discoverable host %s (%s)",
                        current.host,
                        current.mac,
                    )
                    return current

                probe_host = current.host
                probe_port = current.port
                probe_name = f"_discover_{key.replace(':', '')}"
                temp = SuperZenController(
                    id=f"discover-{key}",
                    name=probe_name,
                    label="",
                    host=probe_host,
                    port=probe_port,
                    mac=current.mac,
                )
                label: str | None = None
                async with self._probe_semaphore:
                    latest_before = h.identities.get(mac=discovered.mac)
                    if latest_before is not None:
                        if latest_before.label:
                            return latest_before
                        if latest_before.host != probe_host:
                            probe_host = latest_before.host
                            probe_port = latest_before.port
                            if not is_discoverable_ip(probe_host):
                                h.logger.debug(
                                    "Skipping label probe for non-discoverable host %s (%s)",
                                    probe_host,
                                    current.mac,
                                )
                                return latest_before
                            temp.host = probe_host
                            temp.port = probe_port
                    try:
                        label = await h.commands.query_controller_label(temp)
                    except ZenTimeoutError:
                        h.logger.info(
                            "Discovered controller %s (%s) but label query timed out",
                            probe_host,
                            current.mac,
                        )
                    except Exception as err:
                        h.logger.warning(
                            "Discovered controller %s (%s) but label query failed: %s",
                            probe_host,
                            current.mac,
                            err,
                        )
                    finally:
                        await h.commands._invalidate_client(temp)

                latest = h.identities.get(mac=discovered.mac)
                if not label:
                    return latest or current

                # Merge the probed label into the latest sighting so a fresher
                # last_seen or moved host is never overwritten by a stale snapshot.
                if latest is not None:
                    if latest.host != probe_host:
                        return latest
                    base = latest
                else:
                    base = current

                enriched = DiscoveredController(
                    host=base.host,
                    mac=base.mac,
                    label=label,
                    port=base.port,
                    first_seen=base.first_seen,
                    last_seen=base.last_seen,
                )
                if latest is not None:
                    h.identities.replace(enriched)
                h.logger.info(
                    "Enriched discovered controller %s mac=%s label=%r",
                    enriched.host,
                    enriched.mac,
                    enriched.label,
                )
                return enriched
        finally:
            remaining = self._lock_waiters.get(key, 1) - 1
            if remaining <= 0:
                self._lock_waiters.pop(key, None)
                if h._enrich_locks.get(key) is lock:
                    h._enrich_locks.pop(key, None)
            else:
                self._lock_waiters[key] = remaining

    async def discover(
        self,
        timeout: float = 5.0,
        *,
        enrich_timeout: float = Const.DISCOVER_ENRICH_TIMEOUT,
    ) -> list[DiscoveredController]:
        """Listen for multicast and return controllers heard within timeout seconds.

        Starts event monitoring if needed. Works with zero registered controllers
        and also reports unregistered controllers while already running. Returns
        identities with a packet in this window (last_seen), so a second call
        on a long-lived instance still surfaces controllers that emit again -
        required for HA "add another" / "try discovery again".

        Opens a temporary multicast lease when multicast is not already up
        (e.g. unicast-only runtime). Enriches each discoverable result with a
        command-plane label probe after the listen window, bounded by
        ``enrich_timeout`` so unresponsive/forged hosts cannot stall discovery.
        """
        h = self._host
        window_start = time.time()
        started_here = False
        if not h.is_session_running():
            await h.start()
            started_here = True

        temp_mcast: Lease | None = None
        if not h.event_receiver.is_transport_open(Transport.MULTICAST):
            temp_mcast = await h.event_receiver.acquire(Transport.MULTICAST)
        found: list[DiscoveredController] = []
        try:
            await asyncio.sleep(timeout)
            heard = h.identities.heard_since(window_start)
            for item in heard:
                if is_discoverable_ip(item.host):
                    found.append(item)
                else:
                    h.logger.debug(
                        "Ignoring non-discoverable host %s (%s) during discovery",
                        item.host,
                        item.mac,
                    )
        finally:
            if temp_mcast is not None:
                await temp_mcast.release()
            if started_here:
                await h.stop()

        if not found:
            return []

        tasks: dict[asyncio.Task[DiscoveredController], DiscoveredController] = {
            asyncio.create_task(self.enrich_discovered(d)): d for d in found
        }
        try:
            done, _pending = await asyncio.wait(tasks, timeout=enrich_timeout)
        finally:
            unfinished = [task for task in tasks if not task.done()]
            if unfinished:
                for task in unfinished:
                    task.cancel()
                await asyncio.gather(*unfinished, return_exceptions=True)

        results: list[DiscoveredController] = []
        for task, original in tasks.items():
            if task in done and not task.cancelled() and task.exception() is None:
                candidate = task.result()
            else:
                candidate = original
            latest = h.identities.get(mac=original.mac)
            if latest is not None:
                candidate = latest
            if is_discoverable_ip(candidate.host):
                results.append(candidate)
            else:
                h.logger.debug(
                    "Ignoring non-discoverable host %s (%s) after enrichment",
                    candidate.host,
                    candidate.mac,
                )
        return results
