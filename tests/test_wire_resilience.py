"""Unit tests for Cluster A wire-level resilience."""

from __future__ import annotations

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from helpers_endpoints import fake_endpoint_factory

from zencontrol.api.commands import ZenCommandClient
from zencontrol.api.event_router import ZenEventReceiver
from zencontrol.api.types import Transport
from zencontrol.exceptions import ZenTimeoutError
from zencontrol.interface import EntityContext
from zencontrol.io.command import ZenClient
from zencontrol.io.event import EventConst, ZenEndpoint, ZenEvent
from zencontrol.io.models import ZenRequest, ZenResponse, ZenResponseType
from zencontrol.utils import local_ip_for_remote


@pytest.mark.asyncio
async def test_event_funnel_drop_oldest_under_backpressure() -> None:
    receiver = ZenEventReceiver(max_queue_size=2)

    def evt(n: int) -> ZenEvent:
        return ZenEvent(
            mac=bytes([n]) * 6,
            target=0,
            code=0,
            payload=b"",
            host="127.0.0.1",
            received_at=0.0,
        )

    receiver._enqueue_event(evt(1))
    receiver._enqueue_event(evt(2))
    assert receiver.dropped_events == 0

    receiver._enqueue_event(evt(3))
    assert receiver.dropped_events == 1
    assert receiver._funnel.qsize() == 2

    first = receiver._funnel.get_nowait()
    second = receiver._funnel.get_nowait()
    assert first.mac == bytes([2]) * 6
    assert second.mac == bytes([3]) * 6


@pytest.mark.asyncio
async def test_receiver_acquire_release_owns_consumer_lifecycle() -> None:
    """Acquire starts the shared consumer; last release stops it intentionally."""
    receiver = ZenEventReceiver()
    receiver._endpoint_factory = fake_endpoint_factory()
    unexpected = AsyncMock()
    receiver.on_unexpected_exit = unexpected

    lease = await receiver.acquire(Transport.UNICAST)
    task = receiver.consumer_task
    assert task is not None and not task.done()

    await lease.release()
    assert receiver.consumer_task is None
    assert task.cancelled() or task.done()
    unexpected.assert_not_awaited()

    # Second release is idempotent
    await lease.release()


@pytest.mark.asyncio
async def test_receiver_unexpected_exit_invokes_hook() -> None:
    receiver = ZenEventReceiver()
    receiver._endpoint_factory = fake_endpoint_factory()
    unexpected = AsyncMock()
    receiver.on_unexpected_exit = unexpected

    lease = await receiver.acquire(Transport.UNICAST)
    task = receiver.consumer_task
    assert task is not None
    # Let _consume reach funnel.get(); cancel-before-start skips its finally.
    await asyncio.sleep(0)

    # Cancel without intentional stop - mimics consumer death
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=1.0)
    except asyncio.CancelledError:
        pass

    unexpected.assert_awaited_once()
    await receiver.close()
    await lease.release()


@pytest.mark.asyncio
async def test_multicast_endpoint_joins_before_bind_and_drops_on_close() -> None:
    """Reuse/join must happen before asyncio owns the socket; DROP before close."""
    fake_sock = MagicMock()
    fake_transport = MagicMock()
    fake_transport.is_closing.return_value = False
    fake_transport.get_extra_info.return_value = fake_sock

    with patch("zencontrol.io.event.socket.socket", return_value=fake_sock):
        loop = asyncio.get_running_loop()
        with patch.object(
            loop,
            "create_datagram_endpoint",
            new_callable=AsyncMock,
            return_value=(fake_transport, MagicMock()),
        ) as create_endpoint:
            endpoint = await ZenEndpoint.open(
                unicast=False,
                sink=lambda _event: None,
            )

    create_endpoint.assert_awaited_once()
    assert create_endpoint.await_args.kwargs["sock"] is fake_sock
    assert endpoint._mreq is not None

    # First setsockopt should be SO_REUSEADDR (before bind); ADD_MEMBERSHIP after bind
    first_opt = fake_sock.setsockopt.call_args_list[0].args[:2]
    assert first_opt == (socket.SOL_SOCKET, socket.SO_REUSEADDR)
    assert fake_sock.bind.call_args_list[0] == call(("0.0.0.0", EventConst.MULTICAST_PORT))
    add_call = next(c for c in fake_sock.setsockopt.call_args_list if c.args[:2] == (socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP))
    assert add_call.args[2] == endpoint._mreq
    bind_pos = next(i for i, (name, *_) in enumerate(fake_sock.method_calls) if name == "bind")
    add_pos = next(
        i
        for i, (name, args, _) in enumerate(fake_sock.method_calls)
        if name == "setsockopt" and args[:2] == (socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP)
    )
    assert bind_pos < add_pos

    joined_mreq = add_call.args[2]
    await endpoint.close()

    drop_calls = [c for c in fake_sock.setsockopt.call_args_list if c.args[:2] == (socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP)]
    assert len(drop_calls) == 1
    assert drop_calls[0].args[2] == joined_mreq
    fake_transport.close.assert_called_once()
    assert endpoint._mreq is None


def test_local_ip_for_remote_returns_ipv4() -> None:
    ip = local_ip_for_remote("127.0.0.1")
    assert ip.count(".") == 3
    # Loopback route should advertise a local address (often 127.0.0.1)
    parts = [int(p) for p in ip.split(".")]
    assert all(0 <= p <= 255 for p in parts)


def test_resolve_host_sync_skips_dns_for_ipv4_literal() -> None:
    from zencontrol.utils import resolve_host_sync

    with patch("zencontrol.utils.socket.gethostbyname") as dns:
        assert resolve_host_sync("192.168.1.50") == "192.168.1.50"
        dns.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_host_runs_dns_in_executor() -> None:
    from zencontrol.utils import resolve_host

    with patch("zencontrol.utils.socket.gethostbyname", return_value="10.0.0.1") as dns:
        assert await resolve_host("ctrl.local") == "10.0.0.1"
        dns.assert_called_once_with("ctrl.local")


def test_subscribe_does_not_call_gethostbyname() -> None:
    from zencontrol.api.event_router import ZenEventReceiver

    receiver = ZenEventReceiver()

    async def handler(_ev: object) -> None:
        pass

    with patch("socket.gethostbyname") as dns:
        receiver.subscribe(handler, host="192.168.1.50")
        dns.assert_not_called()


@pytest.mark.asyncio
async def test_send_packet_timeout_invalidates_client_without_blocking_dns() -> None:
    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(
        id=1,
        name="ctrl",
        label="Ctrl",
        host="zen.local",
        port=5108,
    )

    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.send_request_with_retries = AsyncMock(return_value=ZenResponse(ZenResponseType.TIMEOUT))
    fake_client.close = AsyncMock()
    protocol.set_client(ctrl, fake_client)
    ctrl.set_resolved_ip("192.0.2.10")

    # Timeout path must not do a synchronous gethostbyname on the event loop.
    with patch("zencontrol.utils.socket.gethostbyname") as blocking_dns:
        with pytest.raises(ZenTimeoutError):
            await protocol._send_packet(
                ctrl,
                ZenRequest(command=0x10, data=[0x00, 0x00, 0x00, 0x00]),
            )

    blocking_dns.assert_not_called()
    fake_client.close.assert_awaited()
    assert protocol.client_for(ctrl) is None


@pytest.mark.asyncio
async def test_ensure_client_resolves_host_asynchronously() -> None:
    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(
        id=1,
        name="ctrl",
        label="Ctrl",
        host="zen.local",
        port=5108,
    )
    ctrl.set_resolved_ip("192.0.2.10")  # stale cached address

    new_client = MagicMock()
    with (
        patch("zencontrol.api.commands.resolve_host", new=AsyncMock(return_value="192.0.2.99")) as resolve,
        patch("zencontrol.api.commands.ZenClient.create", new=AsyncMock(return_value=new_client)) as create,
    ):
        await protocol._ensure_client(ctrl)

    resolve.assert_awaited_once_with("zen.local")
    assert create.await_args.args[0] == ("192.0.2.99", 5108)
    assert ctrl.ip == "192.0.2.99"


@pytest.mark.asyncio
async def test_ensure_client_recreates_when_disconnected() -> None:
    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(
        id=1,
        name="ctrl",
        label="Ctrl",
        host="127.0.0.1",
        port=5108,
    )
    stale = MagicMock()
    stale.is_connected.return_value = False
    stale.close = AsyncMock()
    protocol.set_client(ctrl, stale)

    new_client = MagicMock()
    new_client.is_connected.return_value = True
    with patch(
        "zencontrol.api.commands.ZenClient.create",
        new=AsyncMock(return_value=new_client),
    ) as create:
        await protocol._ensure_client(ctrl)

    stale.close.assert_awaited()
    create.assert_awaited_once()
    assert protocol.client_for(ctrl) is new_client


def test_multicast_port_matches_specification() -> None:
    """TPI Advanced specifies UDP port 6969 for multicast events."""
    assert EventConst.MULTICAST_PORT == 6969


@pytest.mark.asyncio
async def test_send_request_timeout_with_retries_returns_timeout() -> None:
    """wait_for used to cancel the Future; retries must still yield TIMEOUT."""
    client = ZenClient(("127.0.0.1", 5108))
    client._closed = False
    transport = MagicMock()
    transport.is_closing.return_value = False
    client._transport = transport

    req = ZenRequest(command=0x10, data=[0x00, 0x00, 0x00, 0x00])
    resp = await client.send_request(req, timeout=0.05, retries=1)
    assert resp.response_type == ZenResponseType.TIMEOUT
    assert transport.sendto.call_count == 2


@pytest.mark.asyncio
async def test_send_packet_error_returns_without_raising() -> None:
    from zencontrol.api.types import ZenErrorCode

    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(
        id=1,
        name="ctrl",
        label="Ctrl",
        host="127.0.0.1",
        port=5108,
    )
    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.send_request_with_retries = AsyncMock(
        return_value=ZenResponse(
            ZenResponseType.ERROR,
            data=bytes([ZenErrorCode.PAID_FEATURE]),
        )
    )
    protocol.set_client(ctrl, fake_client)

    response = await protocol._send_packet(
        ctrl,
        ZenRequest(command=0x10, data=[0x00, 0x00, 0x00, 0x00]),
    )
    assert response.response_type == ZenResponseType.ERROR
    assert response.data == bytes([ZenErrorCode.PAID_FEATURE])


def test_mac_requires_six_bytes() -> None:
    protocol = ZenCommandClient()
    with pytest.raises(ValueError, match="6 bytes"):
        EntityContext(commands=protocol).ctrl(
            id=1,
            name="ctrl",
            label="Ctrl",
            host="127.0.0.1",
            port=5108,
            mac="aa:bb",
        )

    ctrl = EntityContext(commands=protocol).ctrl(
        id=1,
        name="ctrl2",
        label="Ctrl",
        host="127.0.0.1",
        port=5108,
        mac="aa:bb:cc:dd:ee:ff",
    )
    assert ctrl.mac_bytes == bytes.fromhex("aabbccddeeff")


@pytest.mark.asyncio
async def test_concurrent_first_sends_create_one_client() -> None:
    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(id=1, name="ctrl", label="Ctrl", host="127.0.0.1", port=5108)
    client = MagicMock()
    client.is_connected.return_value = True

    async def slow_create(*args: object, **kwargs: object) -> MagicMock:
        await asyncio.sleep(0.01)  # let every caller reach the creation path
        return client

    with patch("zencontrol.api.commands.ZenClient.create", new=AsyncMock(side_effect=slow_create)) as create:
        results = await asyncio.gather(*(protocol._ensure_client(ctrl) for _ in range(5)))

    create.assert_awaited_once()
    assert all(result is client for result in results)


@pytest.mark.asyncio
async def test_timeout_fails_concurrent_requests_with_zen_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """One request's timeout closes the client; in-flight siblings must still raise ZenTimeoutError."""
    from zencontrol.io.const import ClientConst

    monkeypatch.setattr(ClientConst, "DEFAULT_TIMEOUT", 0.05)
    loop = asyncio.get_running_loop()
    silent, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0))
    port = silent.get_extra_info("sockname")[1]
    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(id=1, name="ctrl", label="Ctrl", host="127.0.0.1", port=port)
    try:
        first = asyncio.create_task(protocol.query_controller_label(ctrl))
        await asyncio.sleep(0.03)  # second is mid-flight when first times out
        second = asyncio.create_task(protocol.query_controller_label(ctrl))
        results = await asyncio.gather(first, second, return_exceptions=True)
    finally:
        await protocol.aclose()
        silent.close()

    assert [type(r) for r in results] == [ZenTimeoutError, ZenTimeoutError]


@pytest.mark.asyncio
async def test_relative_dali_commands_disable_udp_retries() -> None:
    from zencontrol.api.models import ZenAddress
    from zencontrol.api.types import ZenAddressType

    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(id=1, name="ctrl", label="Ctrl", host="127.0.0.1", port=5108)
    addr = ZenAddress(ctrl=ctrl, type=ZenAddressType.ECG, number=0)

    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.send_request_with_retries = AsyncMock(return_value=ZenResponse(ZenResponseType.OK))
    protocol.set_client(ctrl, fake_client)

    for method in (
        protocol.dali_on_step_up,
        protocol.dali_step_down_off,
        protocol.dali_up,
        protocol.dali_down,
    ):
        fake_client.send_request_with_retries.reset_mock()
        assert await method(addr) is True
        assert fake_client.send_request_with_retries.await_args is not None
        assert fake_client.send_request_with_retries.await_args.kwargs == {"retries": 0}

    # Idempotent commands keep transport default retries.
    fake_client.send_request_with_retries.reset_mock()
    assert await protocol.dali_recall_max(addr) is True
    assert fake_client.send_request_with_retries.await_args is not None
    assert fake_client.send_request_with_retries.await_args.kwargs == {}


@pytest.mark.asyncio
async def test_relative_command_udp_single_send_queue_retry_and_sibling_survival(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """retries=0 sends once on timeout, keeps QUEUE_FAILURE retries, and preserves siblings."""
    from functools import reduce
    from operator import xor
    from zencontrol.api.commands import CMD
    from zencontrol.api.models import ZenAddress
    from zencontrol.api.types import ZenAddressType
    from zencontrol.io.const import ClientConst

    monkeypatch.setattr(ClientConst, "DEFAULT_TIMEOUT", 0.05)
    monkeypatch.setattr(ClientConst, "QUEUE_FAILURE_BASE_DELAY", 0.0)

    def reply(seq: int, kind: ZenResponseType, data: bytes = b"") -> bytes:
        body = bytes([kind, seq, len(data)]) + data
        return body + bytes([reduce(xor, body, 0)])

    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(id=1, name="ctrl", label="Ctrl", host="127.0.0.1", port=5108)
    addr = ZenAddress(ctrl=ctrl, type=ZenAddressType.ECG, number=0)

    client = ZenClient(("127.0.0.1", 5108))
    sent_q: asyncio.Queue[bytes] = asyncio.Queue()
    sent_all: list[bytes] = []

    def record_send(pkt: bytes) -> None:
        sent_all.append(pkt)
        sent_q.put_nowait(pkt)

    transport = MagicMock()
    transport.is_closing.return_value = False
    transport.sendto.side_effect = record_send
    client._transport = transport
    protocol.set_client(ctrl, client)

    # 1. QUEUE_FAILURE still retries even with retries=0.
    queue_task = asyncio.create_task(protocol.dali_up(addr))
    pkt1 = await asyncio.wait_for(sent_q.get(), 1.0)
    client._receive_response(reply(pkt1[1], ZenResponseType.ERROR, bytes([ClientConst.QUEUE_FAILURE])), client.server)
    pkt2 = await asyncio.wait_for(sent_q.get(), 1.0)
    client._receive_response(reply(pkt2[1], ZenResponseType.OK), client.server)
    assert await queue_task is True

    # 2. Lost dali_up datagram sends only once and does NOT kill a concurrent dali_off.
    sent_all.clear()
    up_task = asyncio.create_task(protocol.dali_up(addr))
    up_pkt = await asyncio.wait_for(sent_q.get(), 1.0)
    assert up_pkt[2] == CMD.DALI_UP
    off_task = asyncio.create_task(protocol.dali_off(addr))
    off_pkt = await asyncio.wait_for(sent_q.get(), 1.0)
    assert off_pkt[2] == CMD.DALI_OFF

    with pytest.raises(ZenTimeoutError):
        await up_task

    # Only one DALI_UP datagram was sent, and the shared client is still connected for dali_off.
    assert [pkt[2] for pkt in sent_all].count(CMD.DALI_UP) == 1
    assert protocol.client_for(ctrl) is client
    assert client.is_connected()

    client._receive_response(reply(off_pkt[1], ZenResponseType.OK), client.server)
    assert await off_task is True
    await protocol.aclose()


@pytest.mark.asyncio
async def test_ensure_client_releases_lock_under_contention_and_cancellation() -> None:
    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(id=1, name="temp", label="Temp", host="127.0.0.1", port=5108)
    client = MagicMock()
    client.is_connected.return_value = True

    started = asyncio.Event()
    gate = asyncio.Event()

    async def gated_create(*args: object, **kwargs: object) -> MagicMock:
        started.set()
        await gate.wait()
        return client

    with patch("zencontrol.api.commands.ZenClient.create", new=AsyncMock(side_effect=gated_create)):
        t1 = asyncio.create_task(protocol._ensure_client(ctrl))
        await started.wait()
        t2 = asyncio.create_task(protocol._ensure_client(ctrl))
        t3 = asyncio.create_task(protocol._ensure_client(ctrl))
        await asyncio.sleep(0)
        t3.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t3
        gate.set()
        r1, r2 = await asyncio.gather(t1, t2)

    assert r1 is client and r2 is client
    assert protocol._client_locks == {}
    assert protocol._client_lock_waiters == {}


@pytest.mark.asyncio
async def test_query_scene_levels_pads_short_response() -> None:
    from zencontrol.api.const import Const as ApiConst
    from zencontrol.api.models import ZenAddress
    from zencontrol.api.types import ZenAddressType

    protocol = ZenCommandClient()
    ctrl = EntityContext(commands=protocol).ctrl(id=1, name="ctrl", label="Ctrl", host="127.0.0.1", port=5108)
    addr = ZenAddress(ctrl=ctrl, type=ZenAddressType.ECG, number=0)

    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.send_request_with_retries = AsyncMock(
        return_value=ZenResponse(ZenResponseType.ANSWER, data=bytes([100, 255, 50]))
    )
    protocol.set_client(ctrl, fake_client)

    levels = await protocol.query_scene_levels_by_address(addr)
    assert len(levels) == ApiConst.MAX_SCENE
    assert levels[:3] == [100, None, 50]
    assert levels[3:] == [None] * (ApiConst.MAX_SCENE - 3)
