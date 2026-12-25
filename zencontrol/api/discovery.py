"""
Discovery bookkeeping for unknown controllers
==================================================

This module records controllers heard on the event plane that are unknown,
insofar as there is no corresponding Subscription for them.

"DiscoveredController" is a dataclass that represents a seen controller.
It stores their IP, MAC, label, and a last seen timestamp.

"DiscoveryLog" stores "DiscoveredController" sightings.

"ZenEventReceiver" appends here on the no-subscription branch.

---------------------------------------------------
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable

from ..io.event import ZenEvent
from .models import (
    DEFAULT_CONTROLLER_PORT,
    DiscoveredController,
    mac_bytes_to_str,
    mac_key,
)

DiscoveredHandler = Callable[[DiscoveredController], Awaitable[None]]

# Bounds on unauthenticated multicast discovery sightings.
DEFAULT_MAX_DISCOVERED = 256
DEFAULT_DISCOVERY_BURST = 64
DEFAULT_DISCOVERY_RATE = 2.0  # sustained new unknown MACs/sec after burst
DEFAULT_DEFER_RETRY_INTERVAL = 5.0  # seconds between re-offering a deferred MAC on the same host
RATE_LIMIT_LOG_INTERVAL = 30.0  # seconds between rate-limit warnings


class DiscoveryLog:
    """Sightings of unsubscribed controllers (host/mac/label/last_seen)."""

    def __init__(
        self,
        logger: logging.Logger | None = None,
        *,
        max_entries: int = DEFAULT_MAX_DISCOVERED,
        discovery_burst: int | None = DEFAULT_DISCOVERY_BURST,
        discovery_rate: float = DEFAULT_DISCOVERY_RATE,
        defer_retry_interval: float = DEFAULT_DEFER_RETRY_INTERVAL,
    ) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.on_discovered: DiscoveredHandler | None = None
        self._entries: dict[str, DiscoveredController] = {}
        self._deferred: dict[str, float] = {}
        self._max_entries = max(1, max_entries)
        self._discovery_burst: int | None = None if discovery_burst is None else max(0, discovery_burst)
        self._discovery_rate = max(0.0, discovery_rate)
        self._defer_retry_interval = max(0.0, defer_retry_interval)
        self._tokens: float = float(self._discovery_burst or 0)
        self._last_refill: float = time.monotonic()
        self._rate_limited_count: int = 0
        self._last_rate_limit_log: float = 0.0

    @property
    def discovered(self) -> list[DiscoveredController]:
        return list(self._entries.values())

    def clear(self) -> None:
        self._entries.clear()
        self._deferred.clear()
        self._tokens = float(self._discovery_burst or 0)
        self._last_refill = time.monotonic()
        self._rate_limited_count = 0
        self._last_rate_limit_log = 0.0

    def defer(self, *, mac: bytes | str) -> None:
        """Keep a stored identity visible to manual discover() while allowing re-offer.

        Used when on_discovered could not handle a sighting yet (e.g. pending
        offer cap full, or first sighting came from a non-discoverable host).
        A subsequent sighting re-fires on_discovered immediately if the host
        changes, or once defer_retry_interval elapses.
        """
        key = mac_key(mac)
        if key in self._entries:
            self._deferred[key] = time.monotonic()

    def _consume_discovery_token(self) -> bool:
        """Token bucket for newly seen unknown MACs (None burst disables limiting)."""
        if self._discovery_burst is None:
            return True
        now = time.monotonic()
        elapsed = max(0.0, now - self._last_refill)
        self._last_refill = now
        self._tokens = min(
            float(self._discovery_burst),
            self._tokens + elapsed * self._discovery_rate,
        )
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        self._rate_limited_count += 1
        if self._last_rate_limit_log == 0.0:
            self.logger.warning("Discovery rate limit reached; dropping excess new unknown MAC sightings")
            self._rate_limited_count = 0
            self._last_rate_limit_log = now
        elif now - self._last_rate_limit_log >= RATE_LIMIT_LOG_INTERVAL:
            self.logger.warning(
                "Discovery rate limit active; dropped %d new unknown MAC sighting(s)",
                self._rate_limited_count,
            )
            self._rate_limited_count = 0
            self._last_rate_limit_log = now
        return False

    def _evict_oldest_if_full(self) -> None:
        if len(self._entries) < self._max_entries:
            return
        oldest_key = min(self._entries, key=lambda k: self._entries[k].last_seen)
        del self._entries[oldest_key]
        self._deferred.pop(oldest_key, None)

    def heard_since(self, since: float) -> list[DiscoveredController]:
        """Identities with a packet at or after "since" (discover window filter)."""
        return [d for d in self._entries.values() if d.last_seen >= since]

    def get(self, *, host: str | None = None, mac: bytes | str | None = None) -> DiscoveredController | None:
        if mac is not None:
            return self._entries.get(mac_key(mac))
        if host is not None:
            for d in self._entries.values():
                if d.host == host:
                    return d
        return None

    def forget(self, *, host: str | None = None, mac: bytes | str | None = None) -> None:
        key = mac_key(mac) if mac is not None else None
        removed = [
            k
            for k, d in self._entries.items()
            if (host is not None and d.host == host) or (key is not None and k == key)
        ]
        for k in removed:
            self._entries.pop(k, None)
            self._deferred.pop(k, None)

    def replace(self, discovered: DiscoveredController) -> None:
        """Replace a stored identity (e.g. after a command-plane label probe)."""
        key = mac_key(discovered.mac)
        if key not in self._entries:
            return
        self._entries[key] = discovered

    async def record(self, event: ZenEvent) -> None:
        """Append or refresh a sighting from an unrouted event."""
        mac_str = mac_bytes_to_str(event.mac)
        key = mac_key(mac_str)
        now = event.received_at or time.time()
        existing = self._entries.get(key)
        if existing is not None:
            # Refresh sighting time (and host). Re-fire on_discovered only if
            # the previous offer was deferred and either the host changed or
            # the retry cooldown elapsed.
            refreshed = DiscoveredController(
                host=event.host,
                mac=existing.mac,
                label=existing.label,
                port=existing.port,
                first_seen=existing.first_seen,
                last_seen=now,
            )
            self._entries[key] = refreshed
            deferred_at = self._deferred.get(key)
            if deferred_at is not None and (
                event.host != existing.host
                or time.monotonic() - deferred_at >= self._defer_retry_interval
            ):
                self._deferred.pop(key, None)
                if callable(self.on_discovered):
                    try:
                        await self.on_discovered(refreshed)
                    except Exception as err:
                        self.logger.error("on_discovered callback error: %s", err, exc_info=True)
            return

        if not self._consume_discovery_token():
            return

        self._evict_oldest_if_full()
        discovered = DiscoveredController(
            host=event.host,
            mac=mac_str,
            label=None,
            port=DEFAULT_CONTROLLER_PORT,
            first_seen=now,
            last_seen=now,
        )
        self._entries[key] = discovered
        self.logger.info("Identified ctrl %s mac=%s", event.host, mac_str)
        if callable(self.on_discovered):
            try:
                await self.on_discovered(discovered)
            except Exception as err:
                self.logger.error("on_discovered callback error: %s", err, exc_info=True)
