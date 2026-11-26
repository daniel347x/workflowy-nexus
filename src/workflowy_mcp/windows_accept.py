"""Loop-local Windows accept and connection-lost reset repairs.

The accept and transport sequences derive from CPython asyncio (PSF license).
"""

import asyncio
import inspect
import logging
import socket
import struct
from types import MethodType


# @beacon[
#   id=windows_accept@connection-lost-cleanup,
#   role=install_connection_lost_cleanup: loop-local socket cleanup repair,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Validates call binding before replacing only this loop's plaintext socket factory; connection loss notifies once and always closes and detaches despite reset or callback failures so server close waiters wake without GC.,
# ]
def install_connection_lost_cleanup(loop) -> None:
    """Validate this loop's call seams and install exception-safe socket cleanup.

    No runtime class is patched. Unfamiliar private seams warn and keep their
    existing behavior; installation failure never refuses daemon startup.
    """
    try:
        from asyncio import base_events, proactor_events

        if not isinstance(loop, proactor_events.BaseProactorEventLoop):
            raise TypeError("not a proactor loop")
        factory = loop._make_socket_transport
        if getattr(factory, "_nexus_connection_lost_cleanup", False):
            return
        # Validate the actual call contracts, not a Python-version allowlist.
        if getattr(factory, "__self__", None) is not loop:
            raise TypeError("unfamiliar socket factory binding")
        if tuple(inspect.signature(factory).parameters) != (
            "sock", "protocol", "waiter", "extra", "server",
        ):
            raise TypeError("unfamiliar socket factory signature")
        base = proactor_events._ProactorSocketTransport
        if tuple(inspect.signature(base).parameters) != (
            "loop", "sock", "protocol", "waiter", "extra", "server",
        ):
            raise TypeError("unfamiliar socket transport signature")
        inspect.signature(factory).bind(None, None, None, None, None)
        inspect.signature(base).bind(loop, None, None, None, None, None)
        # Older count-based Server versions use _detach() with no transport.
        # They are a different seam, not a version-number refusal at startup.
        if tuple(inspect.signature(base_events.Server._detach).parameters) != ("self", "transport"):
            raise TypeError("unfamiliar server detach signature")

        class _CleanupSocketTransport(base):
            """Stock socket transport with only terminal cleanup corrected."""

            def _call_connection_lost(self, exc):
                if self._called_connection_lost:
                    return
                # Claim notification BEFORE calling user code: a callback can
                # re-enter directly or arrange another _force_close callback.
                self._called_connection_lost = True
                sock, server = self._sock, self._server
                try:
                    self._protocol.connection_lost(exc)
                finally:
                    try:
                        try:
                            # Keep CPython's shutdown-before-close ordering for
                            # overlapped peer reads, but a reset is already lost.
                            if hasattr(sock, "shutdown") and sock.fileno() != -1:
                                try:
                                    sock.shutdown(socket.SHUT_RDWR)
                                except OSError as error:
                                    if not isinstance(error, ConnectionResetError) and getattr(error, "winerror", None) != 10054:
                                        raise
                                    # The expected reset is the normal WSL case. Keep the
                                    # record exc_info-free: the P0 policy always keeps an
                                    # exception-carrying record, and a plain DEBUG record
                                    # stays muted unless logging resolves to DEBUG.
                                    logging.getLogger(__name__).debug(
                                        "Reset socket during connection-lost shutdown",
                                    )
                        finally:
                            sock.close()
                    finally:
                        self._sock = None
                        try:
                            if server is not None:
                                server._detach(self)
                        finally:
                            self._server = None

        def make_socket_transport(self, sock, protocol, waiter=None, extra=None, server=None):
            return _CleanupSocketTransport(self, sock, protocol, waiter, extra, server)

        make_socket_transport._nexus_connection_lost_cleanup = True
        loop._make_socket_transport = MethodType(make_socket_transport, loop)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Windows connection-lost cleanup unavailable; continuing without patch (%s).",
            type(exc).__name__,
        )


# @beacon[
#   id=windows_accept@install,
#   role=install_accept_retry: independent loop-local Windows networking repairs,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Independently installs exception-safe connection-lost cleanup and WinError 64 accept retry on one loop; unfamiliar seams warn without suppressing the other repair and cancellation or unrelated accept errors still propagate.,
# ]
def install_accept_retry(loop) -> None:
    """Independently repair socket cleanup and reset-peer accept on this loop."""
    install_connection_lost_cleanup(loop)
    try:
        from asyncio import windows_events

        proactor = loop._proactor
        if not isinstance(proactor, windows_events.IocpProactor):
            raise TypeError("not an IOCP proactor")
        if not all(callable(getattr(proactor, name, None)) for name in (
            "accept", "_register_with_iocp", "_get_accept_socket", "_register",
        )):
            raise TypeError("unfamiliar IOCP accept interface")
        # Check the private dependencies before changing the instance, not at
        # its first connection. No Python-version gate: compatible loops work.
        overlapped = windows_events._overlapped
        if not callable(overlapped.Overlapped) or not callable(overlapped.Overlapped.AcceptEx):
            raise TypeError("unfamiliar overlapped accept interface")
        overlapped.SO_UPDATE_ACCEPT_CONTEXT
        windows_events.NULL
        windows_events.socket.SOL_SOCKET

        async def accept_peer(listener):
            while True:
                proactor._register_with_iocp(listener)
                conn = proactor._get_accept_socket(listener.family)
                try:
                    ov = overlapped.Overlapped(windows_events.NULL)
                    ov.AcceptEx(listener.fileno(), conn.fileno())

                    def finish_accept(trans, key, completed):
                        completed.getresult()
                        conn.setsockopt(
                            windows_events.socket.SOL_SOCKET,
                            overlapped.SO_UPDATE_ACCEPT_CONTEXT,
                            struct.pack("@P", listener.fileno()),
                        )
                        conn.settimeout(listener.gettimeout())
                        return conn, conn.getpeername()

                    return await proactor._register(ov, listener, finish_accept)
                except OSError as exc:
                    conn.close()
                    if getattr(exc, "winerror", None) != 64 or listener.fileno() == -1 or loop.is_closed():
                        raise
                    # Discard only this peer; the same caller awaits the next
                    # AcceptEx on the still-open listener, after a loop yield.
                    await asyncio.sleep(0)
                except BaseException:
                    conn.close()
                    raise

        # One owned loop instance only; no global class or runtime-file edits.
        proactor.accept = lambda listener: asyncio.ensure_future(accept_peer(listener), loop=loop)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Windows accept retry unavailable; continuing without patch (%s).",
            type(exc).__name__,
        )
