"""
Wire-level command client for ZenControl TPI Advanced
=====================================================

This module takes care of framing, checksums, sequence numbers, matching replies
to waiters, and retries, but has no knowledge of TPI commands or DALI semantics.

The host creates one long-lived "ZenClient" per controller. It represents one connected
UDP socket talking to one host:port.

You send commands by constructing a "ZenRequest" (opcode + data + "ZenRequestType")
and calling send_request or send_request_with_retries.

You await a "ZenResponse" and interpret the result.

Lost packets are retried by re-sending.

Queue-full errors are retried with a backoff.

Bad packets and transport death surface as "TIMEOUT" / "INVALID" responses rather than
raising exceptions, so callers can use one recovery path.

-----------------------------------------------------
Basic example:

    client = await ZenClient.create(("192.0.2.10", 5108))
    async with client:
        req = ZenRequest(command=0x10, data=[0x01, 0xAA, 0x00, 0x00])
        resp = await client.send_request(req)
        if resp.response_type == ZenResponseType.ANSWER:
            print("Answer:", resp.data)

-----------------------------------------------------
"""
import asyncio
import logging
import time
from collections.abc import Callable
from typing import Self, cast

from .const import ClientConst
from .models import ZenRequest, ZenResponse, ZenResponseType

# UDP datagram protocol
class ZenDatagramProtocol(asyncio.DatagramProtocol):
    def __init__(
        self,
        response_handler: Callable[[bytes, tuple[str, int]], None],
        logger: logging.Logger | None = None,
        on_transport_lost: Callable[[Exception | None], None] | None = None,
    ) -> None:
        self.response_handler = response_handler
        self.logger = logger or logging.getLogger(__name__)
        self.on_transport_lost = on_transport_lost
        self.transport: asyncio.transports.DatagramTransport | None = None
        
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)
        
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            self.response_handler(data, addr)
        except Exception as exc:
            self.logger.error(f"Response handler failed: {exc}", exc_info=exc)
        
    def error_received(self, exc: Exception) -> None:
        self.logger.warning(f"Request protocol error: {exc}")
        if self.on_transport_lost:
            self.on_transport_lost(exc)
        
    def connection_lost(self, exc: Exception | None) -> None:
        if exc:
            self.logger.warning(f"Request connection lost: {exc}")
        else:
            self.logger.info("Request connection closed")
        if self.on_transport_lost:
            self.on_transport_lost(exc)

class ZenClient:
    """
    ZenRequest:  [0x04, seq, command, address, data(3|7), checksum]
    ZenResponse: [response_type, seq, data_len, data..., checksum]
      - checksum = XOR of all preceding bytes
      - seq is 1 byte (0..255), auto-incremented & reused for retries
      - On any non-catastrophic parse problem, deliver ZenResponseType.INVALID instead of raising.
    """

    def __init__(
        self,
        server: tuple[str, int],
        logger: logging.Logger | None = None,
        *,
        print_traffic: bool = False,
    ):
        self.server = server
        self.logger = logger or logging.getLogger(__name__)
        self.print_traffic = print_traffic
        self._transport: asyncio.transports.DatagramTransport | None = None
        self._protocol: ZenDatagramProtocol | None = None
        self._pending: dict[int, tuple[asyncio.Future[ZenResponse], ZenRequest]] = {}
        self._in_flight: int = 0
        self._next_seq: int = 0
        self._closed = False
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()

    @classmethod
    async def create(
        cls,
        server: tuple[str, int],
        logger: logging.Logger | None = None,
        *,
        print_traffic: bool = False,
    ) -> Self:
        self = cls(server, logger, print_traffic=print_traffic)
        loop = asyncio.get_running_loop()
        transport, protocol = await loop.create_datagram_endpoint(
            lambda: ZenDatagramProtocol(
                self._receive_response,
                self.logger,
                on_transport_lost=self._mark_disconnected,
            ),
            remote_addr=server,  # Use connected UDP to maintain connection
        )
        self._transport = transport
        self._protocol = protocol
        self.logger.info(f"Connected to Zen server at {server[0]}:{server[1]}")
        return self

    def _mark_disconnected(self, exc: Exception | None = None) -> None:
        """Mark the client dead after transport loss or close (must not await or take _lock).

        Pending requests resolve as TIMEOUT, never as an exception: callers above
        (ZenCommandClient) turn TIMEOUT into ZenTimeoutError, so a close triggered
        by one request's timeout fails its concurrent siblings the same way.
        """
        if self._closed:
            return
        self._closed = True
        transport = self._transport
        self._transport = None
        # Unblock waiters with TIMEOUT so callers use the normal recovery path
        for fut, req in list(self._pending.values()):
            if not fut.done():
                fut.set_result(ZenResponse(ZenResponseType.TIMEOUT, request=req))
        self._pending.clear()
        if transport is not None and not transport.is_closing():
            transport.close()
        if exc:
            self.logger.debug("ZenClient marked disconnected: %s", exc)

    def _is_disconnected(self) -> bool:
        return self._closed or self._transport is None

    async def send_request(
        self,
        req: ZenRequest,
        *,
        timeout: float | None = None,
        retries: int = ClientConst.DEFAULT_RETRIES,
    ) -> ZenResponse:
        if timeout is None:
            timeout = ClientConst.DEFAULT_TIMEOUT
        timeout = max(ClientConst.MIN_TIMEOUT, min(timeout, ClientConst.MAX_TIMEOUT))
        if retries < 0:
            retries = 0

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[ZenResponse]

        # Hold the lock only for seq allocation + pending registration (not RTT).
        # A closed client answers TIMEOUT rather than raising (see _mark_disconnected).
        async with self._lock:
            if self._is_disconnected():
                return ZenResponse(ZenResponseType.TIMEOUT, request=req)
            fut = loop.create_future()
            req.seq = self._alloc_seq()
            if req.seq in self._pending:
                raise RuntimeError(
                    f"sequence {req.seq} already pending, which shouldn't be possible because we just allocated it"
                )
            self._pending[req.seq] = (fut, req)
            wire = req.to_bytes(checksum=self._checksum)

        try:
            for i in range(retries + 1):
                transport = self._transport
                if self._closed or transport is None:
                    return ZenResponse(ZenResponseType.TIMEOUT, request=req)
                try:
                    req.timestamp = time.time()
                    transport.sendto(wire)
                except OSError as e:
                    self.logger.debug(f"Send failed (attempt {i + 1}): {e}")
                    self._mark_disconnected(e)
                    return ZenResponse(ZenResponseType.TIMEOUT, request=req)
                except Exception as e:
                    self.logger.debug(f"Send failed (attempt {i + 1}): {e}")
                # asyncio.wait does not cancel fut on timeout (unlike wait_for)
                done, _ = await asyncio.wait({fut}, timeout=timeout)
                if done:
                    resp = fut.result()
                    resp.request = req
                    return resp
            return ZenResponse(ZenResponseType.TIMEOUT, request=req)
        finally:
            self._pending.pop(req.seq, None)
            if not fut.done():
                fut.cancel()

    async def send_request_with_retries(
        self,
        req: ZenRequest,
        *,
        timeout: float | None = None,
        retries: int = ClientConst.DEFAULT_RETRIES,
        queue_retries: int = ClientConst.QUEUE_FAILURE_RETRIES,
    ) -> ZenResponse:
        """Like send_request, but retries on TPI QUEUE_FAILURE with backoff."""
        self._in_flight += 1
        try:
            response: ZenResponse | None = None
            for attempt in range(queue_retries + 1):
                response = await self.send_request(req, timeout=timeout, retries=retries)
                if (
                    response.response_type == ZenResponseType.ERROR
                    and response.data
                    and response.data[0] == ClientConst.QUEUE_FAILURE
                    and attempt < queue_retries
                ):
                    delay = ClientConst.QUEUE_FAILURE_BASE_DELAY * (2**attempt)
                    self.logger.debug(
                        "QUEUE_FAILURE from %s:%s, retry %d/%d in %.0fms",
                        self.server[0],
                        self.server[1],
                        attempt + 1,
                        queue_retries,
                        delay * 1000,
                    )
                    await asyncio.sleep(delay)
                    continue
                break
            assert response is not None
            self._maybe_print_traffic(response)
            return response
        finally:
            self._in_flight -= 1

    def _maybe_print_traffic(self, response: ZenResponse) -> None:
        req = response.request
        if not self.print_traffic or req is None or not req.raw_sent:
            return
        if response.response_type is ZenResponseType.TIMEOUT:
            wait_time_ms = (time.time() - req.timestamp) * 1000
            self.logger.info(
                f"REQUEST: [{' '.join(f'0x{b:02X}' for b in req.raw_sent)}]  "
                f"RESPONSE TIMEOUT after {wait_time_ms:.0f}ms"
            )
        elif response.raw_rcvd:
            rtt_ms = (response.timestamp - req.timestamp) * 1000
            self.logger.info(
                f"REQUEST: [{' '.join(f'0x{b:02X}' for b in req.raw_sent)}]  "
                f"RESPONSE: [{' '.join(f'0x{b:02X}' for b in response.raw_rcvd)}]  "
                f"RTT: {rtt_ms:.0f}ms",
            )

    def _receive_response(self, datagram: bytes, addr: tuple[str, int]) -> None:
        
        # Too short to be a valid packet
        if len(datagram) < 4:
            return

        # Extract values
        response_type_byte = datagram[0]
        sequence_byte = datagram[1]
        data_length_byte = datagram[2]
        data_bytes = datagram[3:-1] # may be empty
        checksum_byte = datagram[-1]

        def _fail_pending(reason: str) -> None:
            pending = self._pending.get(sequence_byte)
            if not pending:
                self.logger.debug(
                    "Dropping invalid response (%s) seq=%s from %s",
                    reason,
                    sequence_byte,
                    addr,
                )
                return
            future, request = pending
            if not future.done():
                future.set_result(
                    ZenResponse(
                        ZenResponseType.INVALID,
                        seq=sequence_byte,
                        raw_rcvd=datagram,
                        request=request,
                        addr=addr,
                    )
                )
        
        # Packet length mismatch
        if len(datagram) != data_length_byte + 3 + 1: # data_len + 3 header + 1 checksum
            _fail_pending("length")
            return
        
        # Checksum mismatch
        if checksum_byte != self._checksum(datagram[:-1]):
            _fail_pending("checksum")
            return

        # Unknown response type
        if response_type_byte not in (ZenResponseType.OK, ZenResponseType.ANSWER, ZenResponseType.NO_ANSWER, ZenResponseType.ERROR):
            _fail_pending("type")
            return

        # Valid response
        response = ZenResponse(ZenResponseType(response_type_byte), seq=sequence_byte, data=data_bytes, raw_rcvd=datagram, addr=addr)
        
        # Find the pending request
        if response.seq is None:
            return
        pending = self._pending.get(response.seq)
        if not pending:
            return
        future, request = pending

        # The future has come
        if not future.done():
            response.request = request
            future.set_result(response)

    def _alloc_seq(self) -> int:
        """Allocate a unique sequence number"""
        # Retry up to 256 times to find a free sequence number
        for _ in range(256):
            # By default, try the next sequence number
            proposed_seq = self._next_seq
            # Increment the sequence number
            self._next_seq = (self._next_seq + 1) & 0xFF
            # If the sequence number is not in use, return it
            if proposed_seq not in self._pending:
                return proposed_seq
        raise RuntimeError("All 256 sequence numbers are in use, which is highly improbable")

    def _checksum(self, buf: bytes) -> int:
        acc = 0x00
        for byte in buf:
            acc ^= byte
        return acc

    async def __aenter__(self) -> Self:
        return self
    
    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        await self.close()
    
    def is_connected(self) -> bool:
        """Check if client has a usable datagram transport."""
        return not self._closed and self._transport is not None and not self._transport.is_closing()

    def has_pending(self) -> bool:
        """True when at least one request is awaiting a reply or retrying backoff."""
        return bool(self._pending) or self._in_flight > 0

    async def close(self) -> None:
        """Close the client. Idempotent; pending requests resolve as TIMEOUT."""
        self._mark_disconnected()